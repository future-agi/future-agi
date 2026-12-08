"""Read-only live run snapshot projection and per-run Redis cache."""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, TypedDict, cast

from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Case, F, JSONField, Max, Q, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.constants.live_ended_reasons import (
    STOP_CANCEL_FAILURE_CODES,
    FailureDomain,
    LiveEndedReasonCode,
    LiveTrialEndedReason,
    resolve_live_ended_reason,
)
from simulate.constants.live_view import (
    MAX_LIVE_VIEW_TRIALS,
    TERMINAL_LIVE_RUN_STATUSES,
    CallMonitorProvider,
    LiveAgentConnector,
    LiveListenUnavailableReason,
    LiveRunStatus,
    LiveStageType,
    LiveTrialState,
    LiveTrialVerdict,
    LiveTurnRole,
    LiveViewEventType,
)
from simulate.models import (
    AgentDefinition,
    CallExecution,
    HarnessSuiteMember,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunStopRecord,
    SimulateEvalConfig,
    SimulationRunGroup,
    TestExecution,
)
from simulate.selectors.live_epoch import LiveRunEpoch, resolve_live_epoch
from simulate.selectors.live_pause import (
    ActiveProviderPause,
    LiveRunPause,
    ProviderPauseTracker,
    pause_expires_at_from_payload,
    resolve_live_pause,
)
from simulate.selectors.live_run_status import (
    VOICE_AGENT_TURN_ROLES,
    derive_canceled_live_run_status,
    fallback_transcript_turn_counts,
    resolve_call_scenario_name,
    resolve_call_turn_count,
)
from simulate.selectors.run_resume import (
    INTERRUPTED_JOB_STATES,
    RESUMES,
    SETTLED_RUN_STATUSES,
    _pinned_scenario_docs,
    compute_retried_count,
)
from simulate.selectors.runs import user_executions
from simulate.services.harness_cancel import (
    RunStop,
    cancel_status,
    stop_history,
    stop_summary,
)
from simulate.services.harness_usage import is_billable_receipt
from simulate.services.harness_workers import declared_workers
from simulate.services.hosted_harness import (
    PLATFORM_FAILURE_DOMAINS,
    RERUN_EXECUTION_KEYS,
)
from simulate.services.hosted_harness_ingestion import STARTED_BY_KEY, STARTED_BY_TASK
from simulate.services.run_results_v3 import call_outcome
from simulate.services.run_results_v3_scoring import EvalScoringSpec

logger = logging.getLogger(__name__)

LIVE_RUN_SNAPSHOT_CACHE_VERSION = "v1"
LIVE_RUN_SNAPSHOT_ACTIVE_TTL_SECONDS = 30
LIVE_RUN_SNAPSHOT_TERMINAL_TTL_SECONDS = 300
LIVE_RUN_SNAPSHOT_EPOCH_TTL_SECONDS = 86400
LIVE_RUN_SNAPSHOT_LOCK_TTL_SECONDS = 10
_SNAPSHOT_LOCK_WAIT_BUDGET_SECONDS = 2.0
_SNAPSHOT_LOCK_POLL_INTERVAL_SECONDS = 0.05
_DEFAULT_SNAPSHOT_EPOCH = "0"

_LIVE_VIEW_EVENT_TYPES: frozenset[str] = frozenset(LiveViewEventType.values)
_FULL_PAYLOAD_PROJECTION_EVENT_TYPES: frozenset[str] = frozenset(
    {
        LiveViewEventType.PROVIDER_PAUSED.value,
        LiveViewEventType.PROVIDER_RESUMED.value,
        LiveViewEventType.CALL_MONITOR.value,
    }
)
_COMPLETED_UNSCORABLE_DOMAINS: frozenset[str] = frozenset(
    {
        FailureDomain.GRADING.value,
        FailureDomain.ARTIFACT.value,
    }
)
_MAX_SCENARIO_NAME_LENGTH = 512
_MAX_PERSONA_LABEL_LENGTH = 255
_MAX_PROVIDER_LENGTH = 64


class _ReceiptStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERRORED = "errored"
    SKIPPED = "skipped"


class _HarnessOutcomeStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERRORED = "errored"
    ERROR = "error"
    NO_SCORE = "no_score"
    INCONCLUSIVE = "inconclusive"
    UNMEASURED = "unmeasured"
    SKIPPED = "skipped"


_CALL_STAGE_CONNECTORS: frozenset[str] = frozenset(
    {
        LiveAgentConnector.VAPI.value,
        LiveAgentConnector.RETELL.value,
        LiveAgentConnector.LIVEKIT.value,
        LiveAgentConnector.PHONE.value,
    }
)
_TOOL_LOG_STAGE_CONNECTORS: frozenset[str] = frozenset(
    {LiveAgentConnector.MCP_CLIENT.value}
)
_SOURCE_KIND_CONNECTORS: frozenset[str] = frozenset(
    {
        LiveAgentConnector.GITHUB.value,
        LiveAgentConnector.ARCHIVE.value,
        LiveAgentConnector.REMOTE.value,
    }
)
_PROVIDER_CONNECTORS: frozenset[str] = frozenset(
    {
        LiveAgentConnector.VAPI.value,
        LiveAgentConnector.RETELL.value,
        LiveAgentConnector.LIVEKIT.value,
        LiveAgentConnector.PHONE.value,
    }
)
_VALID_CONNECTORS: frozenset[str] = frozenset(LiveAgentConnector.values)
_UNMEASURED_OUTCOMES: frozenset[str] = frozenset(
    {
        _HarnessOutcomeStatus.NO_SCORE.value,
        _HarnessOutcomeStatus.INCONCLUSIVE.value,
        _HarnessOutcomeStatus.UNMEASURED.value,
    }
)
_ERROR_OUTCOMES: frozenset[str] = frozenset(
    {
        _HarnessOutcomeStatus.ERRORED.value,
        _HarnessOutcomeStatus.ERROR.value,
    }
)
_QUEUED_JOB_STATES: frozenset[str] = frozenset(
    {
        HostedHarnessJob.State.RECEIVED.value,
        HostedHarnessJob.State.QUEUED.value,
        HostedHarnessJob.State.ADMITTED.value,
        HostedHarnessJob.State.PROVISIONING.value,
        HostedHarnessJob.State.RETRY_WAIT.value,
        HostedHarnessJob.State.PARKED.value,
    }
)


class LiveRunAgent(TypedDict):
    type_stage: str
    connector: str
    provider: str | None
    multi_agent: bool


class LiveRunVersions(TypedDict):
    agent_label: str | None
    environment_label: str | None
    suite_label: str | None


class LiveRunCounts(TypedDict):
    total: int
    queued: int
    running: int
    grading: int
    done: int
    passed: int
    failed: int
    not_scored: int
    interrupted: int
    not_started: int


class LiveRunCriticalCounts(TypedDict):
    total: int
    passed: int
    failed: int


class LiveRunGroupRef(TypedDict):
    id: str
    member_count: int
    position: int


class LiveRunListenCapability(TypedDict):
    available: bool
    reason: str | None


class LiveRunResume(TypedDict):
    resumable: bool
    finished: int | None
    unfinished: int | None
    history: list[dict[str, Any]]
    retried_count: int


class LiveTrialRow(TypedDict):
    call_execution_id: str
    scenario_id: str | None
    scenario_key: str
    scenario_name: str
    persona_label: str | None
    trial_index: int
    attempt_number: int
    critical: bool
    state: str
    verdict: str | None
    ended_reason: LiveTrialEndedReason | None
    started_at: str | None
    ended_at: str | None
    turn_count: int


class LiveRunSummary(TypedDict):
    test_execution_id: str
    run_test_id: str
    environment_id: str | None
    ordinal: int
    status: str
    started_at: str | None
    ended_at: str | None
    last_event_at: str | None
    agent: LiveRunAgent
    versions: LiveRunVersions
    counts: LiveRunCounts
    critical: LiveRunCriticalCounts
    pause: LiveRunPause | None
    stop: RunStop | None
    stops: list[RunStop]
    resume: LiveRunResume
    epoch: LiveRunEpoch | None
    group: LiveRunGroupRef | None
    listen_live: LiveRunListenCapability


class LiveRunSnapshot(TypedDict):
    cursor: str
    server_now: str
    run: LiveRunSummary
    trials: list[LiveTrialRow]


@dataclass
class _TrialEventState:
    started: bool = False
    connected: bool = False
    grading: bool = False
    started_at: datetime | None = None
    turn_indices: set[int] = field(default_factory=set)
    fallback_turn_count: int = 0
    has_monitor: bool = False
    monitor_expires_at: datetime | None = None

    @property
    def turn_count(self) -> int:
        return len(self.turn_indices) + self.fallback_turn_count


@dataclass(frozen=True)
class _EventProjection:
    cursor: str
    last_event_at: datetime | None
    by_scenario_key: dict[str, _TrialEventState]
    observed_multi_agent: bool
    active_pauses: tuple[ActiveProviderPause, ...] = ()


@dataclass(frozen=True, slots=True)
class _CallSnapshotRow:
    id: uuid.UUID
    scenario_id: uuid.UUID | None
    status: str
    call_metadata: Any
    eval_outputs: Any
    started_at: datetime | None
    ended_at: datetime | None
    completed_at: datetime | None
    ended_reason: str | None
    scenario_metadata: Any = None
    conversation_metrics_data: Any = None


_CallProjectionRow = CallExecution | _CallSnapshotRow


@dataclass(frozen=True, slots=True)
class _TrialSource:
    call_execution: _CallSnapshotRow
    scenario_id: uuid.UUID | None
    scenario_key: str
    case_key: str
    scenario_name: str
    persona_label: str | None
    trial_index: int
    critical: bool
    execution_id: uuid.UUID | None
    registration_id: uuid.UUID | None


def live_run_snapshot_epoch_cache_key(test_execution_id: uuid.UUID | str) -> str:
    return (
        f"simulate:live-run:snapshot-epoch:{LIVE_RUN_SNAPSHOT_CACHE_VERSION}"
        f":{test_execution_id}"
    )


def live_run_snapshot_cache_key(
    test_execution_id: uuid.UUID | str,
    *,
    epoch: str = _DEFAULT_SNAPSHOT_EPOCH,
) -> str:
    return (
        f"simulate:live-run:snapshot:{LIVE_RUN_SNAPSHOT_CACHE_VERSION}"
        f":{test_execution_id}:{epoch}"
    )


def live_run_liveness_cache_key(test_execution_id: uuid.UUID | str) -> str:
    return (
        f"simulate:live-run:liveness:{LIVE_RUN_SNAPSHOT_CACHE_VERSION}"
        f":{test_execution_id}"
    )


def live_run_turns_cache_key(test_execution_id: uuid.UUID | str) -> str:
    return (
        f"simulate:live-run:turns:{LIVE_RUN_SNAPSHOT_CACHE_VERSION}:{test_execution_id}"
    )


def live_run_snapshot_lock_key(
    test_execution_id: uuid.UUID | str,
    *,
    epoch: str = _DEFAULT_SNAPSHOT_EPOCH,
) -> str:
    return (
        f"simulate:live-run:snapshot-lock:{LIVE_RUN_SNAPSHOT_CACHE_VERSION}"
        f":{test_execution_id}:{epoch}"
    )


def _read_snapshot_epoch(test_execution_id: str) -> str:
    epoch_key = live_run_snapshot_epoch_cache_key(test_execution_id)
    try:
        raw_epoch = cache.get(epoch_key)
    except Exception:
        logger.warning(
            "live_run_snapshot_cache_read_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": epoch_key},
            exc_info=True,
        )
        return _DEFAULT_SNAPSHOT_EPOCH
    if isinstance(raw_epoch, str) and raw_epoch:
        return raw_epoch
    return _DEFAULT_SNAPSHOT_EPOCH


def _bump_snapshot_epoch(test_execution_id: str) -> None:
    epoch_key = live_run_snapshot_epoch_cache_key(test_execution_id)
    new_epoch = uuid.uuid4().hex
    try:
        cache.set(
            epoch_key,
            new_epoch,
            timeout=LIVE_RUN_SNAPSHOT_EPOCH_TTL_SECONDS,
        )
    except Exception:
        logger.warning(
            "live_run_snapshot_cache_delete_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": epoch_key},
            exc_info=True,
        )


def invalidate_live_run_snapshot(
    test_execution_id: uuid.UUID | str | None,
) -> None:
    """Advance a run's snapshot cache epoch after the surrounding transaction commits."""
    if test_execution_id is None:
        return
    execution_id_text = str(test_execution_id)
    transaction.on_commit(
        lambda: _bump_snapshot_epoch(execution_id_text),
        robust=True,
    )


_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_LIVENESS_LOCAL_LOCK = threading.Lock()
_LIVENESS_UPDATE_LUA = """
local key = KEYS[1]
local incoming_ts_us = tonumber(ARGV[1]) or -1
local incoming_iso = ARGV[2] or ""
local incoming_cursor = tonumber(ARGV[3]) or -1
local ttl = tonumber(ARGV[4]) or 300

local cur_ts_us = tonumber(redis.call("HGET", key, "ts_us")) or -1
local cur_cursor = tonumber(redis.call("HGET", key, "cursor")) or -1

local changed = false
if incoming_ts_us >= 0 and incoming_ts_us > cur_ts_us and incoming_iso ~= "" then
    redis.call("HSET", key, "ts_us", ARGV[1], "last_event_at", incoming_iso)
    changed = true
end
if incoming_cursor > 0 and incoming_cursor > cur_cursor then
    redis.call("HSET", key, "cursor", ARGV[3])
    changed = true
end
if changed or redis.call("EXISTS", key) == 1 then
    redis.call("EXPIRE", key, ttl)
end
return {
    redis.call("HGET", key, "last_event_at") or "",
    redis.call("HGET", key, "cursor") or "",
}
"""


def _timestamp_to_epoch_us(value: datetime | None) -> int | None:
    if value is None:
        return None
    aware = (
        value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    )
    return (aware - _UTC_EPOCH) // timedelta(microseconds=1)


def _decode_redis_str(raw: object) -> str | None:
    if isinstance(raw, bytes):
        decoded = raw.decode("utf-8", errors="ignore")
        return decoded or None
    if isinstance(raw, str):
        return raw or None
    return None


def _get_liveness_redis_client(*, write: bool = True) -> Any | None:
    client_wrapper = getattr(cache, "client", None)
    get_client = getattr(client_wrapper, "get_client", None)
    if not callable(get_client):
        return None
    return get_client(write=write)


def _redis_liveness_raw_key(liveness_key: str) -> str:
    make_key = getattr(cache, "make_key", None)
    if callable(make_key):
        return str(make_key(liveness_key))
    return liveness_key


def _read_liveness_cache(test_execution_id: str) -> dict[str, Any] | None:
    liveness_key = live_run_liveness_cache_key(test_execution_id)
    try:
        redis_client = _get_liveness_redis_client(write=False)
        if redis_client is not None:
            raw_key = _redis_liveness_raw_key(liveness_key)
            raw_iso, raw_cursor = redis_client.hmget(raw_key, "last_event_at", "cursor")
            last_event_at = _decode_redis_str(raw_iso)
            cursor_text = _decode_redis_str(raw_cursor)
            parsed_cursor = (
                int(cursor_text)
                if cursor_text is not None and cursor_text.isdigit()
                else None
            )
            if last_event_at is None and parsed_cursor is None:
                return None
            return {"last_event_at": last_event_at, "cursor": parsed_cursor}
        raw = cache.get(liveness_key)
    except Exception:
        logger.warning(
            "live_run_liveness_cache_read_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": liveness_key},
            exc_info=True,
        )
        return None
    return raw if isinstance(raw, dict) else None


def _write_liveness_cache(
    test_execution_id: str,
    *,
    last_event_at: str | None,
    cursor: int | None,
) -> None:
    liveness_key = live_run_liveness_cache_key(test_execution_id)
    incoming_dt = _parse_timestamp(last_event_at)
    incoming_ts_us = _timestamp_to_epoch_us(incoming_dt)
    incoming_cursor = (
        cursor
        if isinstance(cursor, int) and not isinstance(cursor, bool) and cursor > 0
        else -1
    )

    try:
        redis_client = _get_liveness_redis_client(write=True)
        if redis_client is not None:
            raw_key = _redis_liveness_raw_key(liveness_key)
            redis_client.eval(
                _LIVENESS_UPDATE_LUA,
                1,
                raw_key,
                str(incoming_ts_us if incoming_ts_us is not None else -1),
                last_event_at if incoming_ts_us is not None and last_event_at else "",
                str(incoming_cursor),
                str(LIVE_RUN_SNAPSHOT_TERMINAL_TTL_SECONDS),
            )
            return

        with _LIVENESS_LOCAL_LOCK:
            raw_existing = cache.get(liveness_key)
            existing = raw_existing if isinstance(raw_existing, dict) else {}
            merged_last_event_at = existing.get("last_event_at")
            if (
                incoming_dt is not None
                and isinstance(last_event_at, str)
                and last_event_at
            ):
                existing_dt = _parse_timestamp(merged_last_event_at)
                if existing_dt is None or incoming_dt > existing_dt:
                    merged_last_event_at = last_event_at

            existing_cursor = existing.get("cursor")
            merged_cursor = (
                existing_cursor
                if isinstance(existing_cursor, int)
                and not isinstance(existing_cursor, bool)
                else None
            )
            if incoming_cursor > 0 and (
                merged_cursor is None or incoming_cursor > merged_cursor
            ):
                merged_cursor = incoming_cursor

            cache.set(
                liveness_key,
                {"last_event_at": merged_last_event_at, "cursor": merged_cursor},
                timeout=LIVE_RUN_SNAPSHOT_TERMINAL_TTL_SECONDS,
            )
    except Exception:
        logger.warning(
            "live_run_liveness_cache_write_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": liveness_key},
            exc_info=True,
        )


def update_live_run_liveness(
    test_execution_id: uuid.UUID | str | None,
    *,
    last_event_at: datetime | None,
    cursor: int | None = None,
) -> None:
    """Refresh lightweight liveness metadata without invalidating the full snapshot cache."""
    if test_execution_id is None:
        return
    if last_event_at is None and (cursor is None or cursor <= 0):
        return
    execution_id_text = str(test_execution_id)
    last_event_at_iso = (
        _format_timestamp(last_event_at) if last_event_at is not None else None
    )
    transaction.on_commit(
        lambda: _write_liveness_cache(
            execution_id_text,
            last_event_at=last_event_at_iso,
            cursor=cursor,
        ),
        robust=True,
    )


_TURN_OVERLAY_META_FIELD = "__meta__"
_TURN_OVERLAY_SCENARIO_PREFIX = "s:"
_SNAPSHOT_LOCK_LOCAL_LOCK = threading.Lock()
_SNAPSHOT_LOCK_RELEASE_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""
_TURN_OVERLAY_MERGE_LUA = """
local key = KEYS[1]
local ttl = tonumber(ARGV[1]) or 300
local meta_multi_seq = tonumber(ARGV[2]) or 0
if meta_multi_seq > 0 then
    local raw_meta = redis.call("HGET", key, "__meta__")
    local meta = {}
    if raw_meta and raw_meta ~= "" then
        local ok, parsed = pcall(cjson.decode, raw_meta)
        if ok and type(parsed) == "table" then
            meta = parsed
        end
    end
    local existing_seq = tonumber(meta["multi_agent_seq"]) or 0
    if existing_seq == 0 or meta_multi_seq < existing_seq then
        meta["multi_agent_seq"] = meta_multi_seq
        redis.call("HSET", key, "__meta__", cjson.encode(meta))
    end
end
for i = 3, #ARGV, 2 do
    local field = ARGV[i]
    local incoming = cjson.decode(ARGV[i + 1])
    local raw_existing = redis.call("HGET", key, field)
    local current = nil
    if raw_existing and raw_existing ~= "" then
        local ok, parsed = pcall(cjson.decode, raw_existing)
        if ok and type(parsed) == "table" then
            current = parsed
        end
    end
    if current == nil or (tonumber(current["a"]) or 0) < (tonumber(incoming["a"]) or 0) then
        current = incoming
    elseif (tonumber(current["a"]) or 0) == (tonumber(incoming["a"]) or 0) then
        if (tonumber(incoming["max_seq"]) or 0) > (tonumber(current["max_seq"]) or 0) then
            current["max_seq"] = incoming["max_seq"]
        end
        if (not current["started_at"] or current["started_at"] == cjson.null or current["started_at"] == "") and incoming["started_at"] and incoming["started_at"] ~= cjson.null then
            current["started_at"] = incoming["started_at"]
        end
        local turns = current["t"]
        if type(turns) ~= "table" then
            turns = {}
            current["t"] = turns
        end
        for turn_key, pair in pairs(incoming["t"]) do
            local existing_pair = turns[turn_key]
            if type(existing_pair) ~= "table" then
                turns[turn_key] = pair
            else
                local any_seq = tonumber(existing_pair[1]) or 0
                local in_any = tonumber(pair[1]) or 0
                if in_any > 0 and (any_seq == 0 or in_any < any_seq) then
                    existing_pair[1] = in_any
                end
                local agent_seq = tonumber(existing_pair[2]) or 0
                local in_agent = tonumber(pair[2]) or 0
                if in_agent > 0 and (agent_seq == 0 or in_agent < agent_seq) then
                    existing_pair[2] = in_agent
                end
            end
        end
    end
    redis.call("HSET", key, field, cjson.encode(current))
end
redis.call("EXPIRE", key, ttl)
return 1
"""


def _merge_turn_overlay_entry(
    existing: dict[str, Any] | None, incoming: dict[str, Any]
) -> dict[str, Any]:
    if existing is None or int(existing.get("a", 0)) < int(incoming["a"]):
        return {
            "a": int(incoming["a"]),
            "started_at": incoming.get("started_at"),
            "max_seq": int(incoming["max_seq"]),
            "t": {k: [int(v[0]), int(v[1])] for k, v in incoming["t"].items()},
        }
    if int(existing.get("a", 0)) > int(incoming["a"]):
        return existing
    merged_turns: dict[str, list[int]] = {
        k: [int(v[0]), int(v[1])]
        for k, v in (existing.get("t") or {}).items()
        if isinstance(v, (list, tuple)) and len(v) == 2
    }
    for turn_key, pair in incoming["t"].items():
        in_any, in_agent = int(pair[0]), int(pair[1])
        cur = merged_turns.get(turn_key)
        if cur is None:
            merged_turns[turn_key] = [in_any, in_agent]
        else:
            if in_any > 0 and (cur[0] == 0 or in_any < cur[0]):
                cur[0] = in_any
            if in_agent > 0 and (cur[1] == 0 or in_agent < cur[1]):
                cur[1] = in_agent
    return {
        "a": int(existing["a"]),
        "started_at": existing.get("started_at") or incoming.get("started_at"),
        "max_seq": max(int(existing.get("max_seq", 0)), int(incoming["max_seq"])),
        "t": merged_turns,
    }


def _write_turn_overlay_cache(
    test_execution_id: str,
    *,
    attempt_number: int,
    scenario_entries: dict[str, dict[str, Any]],
    multi_agent_seq: int,
) -> None:
    if not scenario_entries and multi_agent_seq <= 0:
        return
    turns_key = live_run_turns_cache_key(test_execution_id)
    try:
        redis_client = _get_liveness_redis_client(write=True)
        if redis_client is not None:
            raw_key = _redis_liveness_raw_key(turns_key)
            args: list[str] = [
                str(LIVE_RUN_SNAPSHOT_TERMINAL_TTL_SECONDS),
                str(multi_agent_seq),
            ]
            for scenario_key, entry in scenario_entries.items():
                args.append(f"{_TURN_OVERLAY_SCENARIO_PREFIX}{scenario_key}")
                args.append(json.dumps(entry, separators=(",", ":")))
            redis_client.eval(_TURN_OVERLAY_MERGE_LUA, 1, raw_key, *args)
            return

        with _LIVENESS_LOCAL_LOCK:
            raw_existing = cache.get(turns_key)
            stored: dict[str, Any] = (
                dict(raw_existing) if isinstance(raw_existing, dict) else {}
            )
            if multi_agent_seq > 0:
                meta = (
                    dict(stored.get(_TURN_OVERLAY_META_FIELD) or {})
                    if isinstance(stored.get(_TURN_OVERLAY_META_FIELD), dict)
                    else {}
                )
                prev_multi = int(meta.get("multi_agent_seq") or 0)
                if prev_multi == 0 or multi_agent_seq < prev_multi:
                    meta["multi_agent_seq"] = multi_agent_seq
                    stored[_TURN_OVERLAY_META_FIELD] = meta
            for scenario_key, incoming in scenario_entries.items():
                field_name = f"{_TURN_OVERLAY_SCENARIO_PREFIX}{scenario_key}"
                cur = stored.get(field_name)
                stored[field_name] = _merge_turn_overlay_entry(
                    cur if isinstance(cur, dict) else None,
                    incoming,
                )
            cache.set(turns_key, stored, timeout=LIVE_RUN_SNAPSHOT_TERMINAL_TTL_SECONDS)
    except Exception:
        logger.warning(
            "live_run_turn_overlay_write_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": turns_key},
            exc_info=True,
        )


def _delete_turn_overlay_keys(
    test_execution_id: str, scenario_keys: Sequence[str]
) -> None:
    if not scenario_keys:
        return
    turns_key = live_run_turns_cache_key(test_execution_id)
    fields = [f"{_TURN_OVERLAY_SCENARIO_PREFIX}{key}" for key in scenario_keys]
    try:
        redis_client = _get_liveness_redis_client(write=True)
        if redis_client is not None:
            raw_key = _redis_liveness_raw_key(turns_key)
            redis_client.hdel(raw_key, *fields)
            return
        with _LIVENESS_LOCAL_LOCK:
            raw_existing = cache.get(turns_key)
            if isinstance(raw_existing, dict):
                updated = {k: v for k, v in raw_existing.items() if k not in fields}
                cache.set(
                    turns_key, updated, timeout=LIVE_RUN_SNAPSHOT_TERMINAL_TTL_SECONDS
                )
    except Exception:
        logger.warning(
            "live_run_turn_overlay_delete_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": turns_key},
            exc_info=True,
        )


def _read_turn_overlay_cache(test_execution_id: str) -> dict[str, Any] | None:
    turns_key = live_run_turns_cache_key(test_execution_id)
    try:
        redis_client = _get_liveness_redis_client(write=False)
        if redis_client is not None:
            raw_key = _redis_liveness_raw_key(turns_key)
            raw_map = redis_client.hgetall(raw_key)
            if not raw_map:
                return None
            parsed: dict[str, Any] = {}
            for raw_field, raw_val in raw_map.items():
                field_name = _decode_redis_str(raw_field)
                val_text = _decode_redis_str(raw_val)
                if not field_name or not val_text:
                    continue
                try:
                    entry = json.loads(val_text)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    parsed[field_name] = entry
            return parsed or None
        raw = cache.get(turns_key)
    except Exception:
        logger.warning(
            "live_run_turn_overlay_read_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": turns_key},
            exc_info=True,
        )
        return None
    return raw if isinstance(raw, dict) and raw else None


def record_live_run_turn_overlay(
    test_execution_id: uuid.UUID | str | None,
    *,
    attempt_number: int,
    turn_events: Sequence[tuple[int, Mapping[str, Any]]],
) -> None:
    """Record scenario_turn metadata in Redis so cached snapshots stay fresh without invalidating."""
    if test_execution_id is None or not turn_events:
        return
    scenario_entries: dict[str, dict[str, Any]] = {}
    multi_agent_seq = 0
    for seq, item in turn_events:
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
            continue
        payload = item.get("payload")
        if not isinstance(payload, Mapping):
            continue
        raw_role = payload.get("role")
        normalized_role = raw_role.strip().lower() if isinstance(raw_role, str) else ""
        if (
            payload.get("handoff") is not None
            or normalized_role == LiveTurnRole.WORKER.value
        ):
            if multi_agent_seq == 0 or seq < multi_agent_seq:
                multi_agent_seq = seq
        scenario_key = item.get("scenario_key") or payload.get("scenario_key")
        if not isinstance(scenario_key, str) or not scenario_key:
            continue
        raw_turn = payload.get("turn")
        if (
            isinstance(raw_turn, int)
            and not isinstance(raw_turn, bool)
            and raw_turn >= 0
        ):
            turn_key = str(raw_turn)
        elif isinstance(raw_turn, str) and raw_turn.isascii() and raw_turn.isdigit():
            turn_key = str(int(raw_turn))
        else:
            turn_key = f"f:{seq}"
        is_voice_agent = normalized_role in VOICE_AGENT_TURN_ROLES
        at_iso = item.get("at") if isinstance(item.get("at"), str) else None
        entry = scenario_entries.get(scenario_key)
        if entry is None:
            entry = {
                "a": max(1, int(attempt_number or 1)),
                "started_at": at_iso,
                "max_seq": seq,
                "t": {},
            }
            scenario_entries[scenario_key] = entry
        else:
            if seq > entry["max_seq"]:
                entry["max_seq"] = seq
            if entry["started_at"] is None and at_iso is not None:
                entry["started_at"] = at_iso
        agent_seq = seq if is_voice_agent else 0
        existing_pair = entry["t"].get(turn_key)
        if existing_pair is None:
            entry["t"][turn_key] = [seq, agent_seq]
        else:
            if seq < existing_pair[0]:
                existing_pair[0] = seq
            if agent_seq > 0 and (
                existing_pair[1] == 0 or agent_seq < existing_pair[1]
            ):
                existing_pair[1] = agent_seq
    if not scenario_entries and multi_agent_seq <= 0:
        return
    execution_id_text = str(test_execution_id)
    normalized_attempt = max(1, int(attempt_number or 1))
    transaction.on_commit(
        lambda: _write_turn_overlay_cache(
            execution_id_text,
            attempt_number=normalized_attempt,
            scenario_entries=scenario_entries,
            multi_agent_seq=multi_agent_seq,
        ),
        robust=True,
    )


def clear_live_run_turn_overlay(
    test_execution_id: uuid.UUID | str | None,
    *,
    scenario_keys: Sequence[str],
) -> None:
    """Drop per-scenario turn overlay entries when a trial is retried."""
    if test_execution_id is None or not scenario_keys:
        return
    execution_id_text = str(test_execution_id)
    keys_tuple = tuple(dict.fromkeys(scenario_keys))
    transaction.on_commit(
        lambda: _delete_turn_overlay_keys(execution_id_text, keys_tuple),
        robust=True,
    )


def _acquire_snapshot_lock(
    lock_key: str, lock_token: str, test_execution_id: str
) -> bool | None:
    try:
        redis_client = _get_liveness_redis_client(write=True)
        if redis_client is not None:
            raw_key = _redis_liveness_raw_key(lock_key)
            return bool(
                redis_client.set(
                    raw_key,
                    lock_token,
                    nx=True,
                    ex=LIVE_RUN_SNAPSHOT_LOCK_TTL_SECONDS,
                )
            )
        return bool(
            cache.add(
                lock_key,
                lock_token,
                timeout=LIVE_RUN_SNAPSHOT_LOCK_TTL_SECONDS,
            )
        )
    except Exception:
        logger.warning(
            "live_run_snapshot_lock_acquire_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": lock_key},
            exc_info=True,
        )
        return None


def _release_snapshot_lock(
    lock_key: str, lock_token: str, test_execution_id: str
) -> None:
    try:
        redis_client = _get_liveness_redis_client(write=True)
        if redis_client is not None:
            raw_key = _redis_liveness_raw_key(lock_key)
            redis_client.eval(_SNAPSHOT_LOCK_RELEASE_LUA, 1, raw_key, lock_token)
            return
        with _SNAPSHOT_LOCK_LOCAL_LOCK:
            if cache.get(lock_key) == lock_token:
                cache.delete(lock_key)
    except Exception:
        logger.warning(
            "live_run_snapshot_lock_release_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": lock_key},
            exc_info=True,
        )


def _overlay_cached_liveness(
    cached: LiveRunSnapshot,
    test_execution_id: str,
    *,
    server_now: datetime,
) -> LiveRunSnapshot:
    cursor = cached["cursor"]
    cached_cursor_int = (
        int(cursor) if isinstance(cursor, str) and cursor.isdigit() else 0
    )
    run_summary: LiveRunSummary = dict(cached["run"])  # type: ignore[assignment]
    trials = cached["trials"]
    if run_summary.get("status") not in TERMINAL_LIVE_RUN_STATUSES:
        liveness = _read_liveness_cache(test_execution_id)
        fresh_cursor_int = cached_cursor_int
        if liveness is not None:
            fresh_last_event_at = liveness.get("last_event_at")
            if isinstance(fresh_last_event_at, str) and fresh_last_event_at:
                incoming_dt = _parse_timestamp(fresh_last_event_at)
                cached_dt = _parse_timestamp(run_summary.get("last_event_at"))
                if incoming_dt is not None and (
                    cached_dt is None or incoming_dt > cached_dt
                ):
                    run_summary["last_event_at"] = fresh_last_event_at
            fresh_cursor = liveness.get("cursor")
            if (
                isinstance(fresh_cursor, int)
                and not isinstance(fresh_cursor, bool)
                and fresh_cursor > cached_cursor_int
            ):
                fresh_cursor_int = fresh_cursor
                cursor = str(fresh_cursor)
        if fresh_cursor_int > cached_cursor_int:
            turn_overlay = _read_turn_overlay_cache(test_execution_id)
            if turn_overlay is not None:
                meta = turn_overlay.get(_TURN_OVERLAY_META_FIELD)
                if isinstance(meta, Mapping):
                    multi_seq = meta.get("multi_agent_seq")
                    if (
                        isinstance(multi_seq, int)
                        and multi_seq > cached_cursor_int
                        and not run_summary["agent"].get("multi_agent")
                    ):
                        run_summary["agent"] = {
                            **run_summary["agent"],
                            "multi_agent": True,
                        }
                is_voice = (
                    run_summary.get("agent", {}).get("type_stage")
                    == LiveStageType.CALL.value
                )
                active_states = {
                    LiveTrialState.QUEUED.value,
                    LiveTrialState.RUNNING.value,
                    LiveTrialState.GRADING.value,
                }
                updated_trials: list[LiveTrialRow] | None = None
                counts_copy: LiveRunCounts | None = None
                for idx, trial in enumerate(trials):
                    if trial.get("state") not in active_states:
                        continue
                    entry = turn_overlay.get(
                        f"{_TURN_OVERLAY_SCENARIO_PREFIX}{trial['scenario_key']}"
                    )
                    if not isinstance(entry, Mapping):
                        continue
                    max_seq = entry.get("max_seq")
                    if not isinstance(max_seq, int) or max_seq <= cached_cursor_int:
                        continue
                    if int(entry.get("a") or 1) != int(
                        trial.get("attempt_number") or 1
                    ):
                        continue
                    turns_map = entry.get("t")
                    delta = 0
                    if isinstance(turns_map, Mapping):
                        seq_index = 1 if is_voice else 0
                        for pair in turns_map.values():
                            if (
                                isinstance(pair, (list, tuple))
                                and len(pair) == 2
                                and isinstance(pair[seq_index], int)
                                and pair[seq_index] > cached_cursor_int
                            ):
                                delta += 1
                    promote_running = trial["state"] == LiveTrialState.QUEUED.value
                    if delta == 0 and not promote_running:
                        continue
                    if updated_trials is None:
                        updated_trials = list(trials)
                    trial_copy: LiveTrialRow = dict(trial)  # type: ignore[assignment]
                    trial_copy["turn_count"] = max(0, int(trial["turn_count"]) + delta)
                    if promote_running:
                        trial_copy["state"] = LiveTrialState.RUNNING.value
                        if trial_copy["started_at"] is None and isinstance(
                            entry.get("started_at"), str
                        ):
                            trial_copy["started_at"] = entry["started_at"]
                        if counts_copy is None:
                            counts_copy = dict(run_summary["counts"])  # type: ignore[assignment]
                        counts_copy["queued"] = max(0, counts_copy["queued"] - 1)
                        counts_copy["running"] = counts_copy["running"] + 1
                    updated_trials[idx] = trial_copy
                if updated_trials is not None:
                    trials = updated_trials
                if counts_copy is not None:
                    run_summary["counts"] = counts_copy
    return {
        "cursor": cursor,
        "server_now": _format_timestamp(server_now),
        "run": run_summary,
        "trials": trials,
    }


def _read_snapshot_cache(
    cache_key: str,
    test_execution_id: str,
    *,
    server_now: datetime,
) -> LiveRunSnapshot | None:
    try:
        cached = cache.get(cache_key)
    except Exception:
        logger.warning(
            "live_run_snapshot_cache_read_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": cache_key},
            exc_info=True,
        )
        return None
    if not isinstance(cached, dict):
        return None
    snapshot = cached.get("snapshot")
    if not isinstance(snapshot, dict) or not (
        {"cursor", "run", "trials"} <= set(snapshot.keys())
    ):
        return None
    compare_now = (
        server_now.astimezone(UTC)
        if server_now.tzinfo is not None
        else server_now.replace(tzinfo=UTC)
    )
    listen_expires_at = _parse_timestamp(cached.get("listen_expires_at"))
    if listen_expires_at is not None and compare_now >= listen_expires_at:
        return None
    run_summary = snapshot.get("run")
    cached_pause = (
        run_summary.get("pause") if isinstance(run_summary, Mapping) else None
    )
    pause_expires_at = _parse_timestamp(cached.get("pause_expires_at"))
    if pause_expires_at is None and cached_pause is not None:
        pause_expires_at = pause_expires_at_from_payload(cached_pause)
        if pause_expires_at is None:
            return None
    if pause_expires_at is not None and compare_now > pause_expires_at:
        return None
    return snapshot  # type: ignore[return-value]


def _write_snapshot_cache(
    cache_key: str,
    test_execution_id: str,
    snapshot: LiveRunSnapshot,
    ttl_seconds: int,
    *,
    listen_expires_at: datetime | None,
) -> None:
    pause_expires_at = pause_expires_at_from_payload(snapshot["run"]["pause"])
    envelope = {
        "snapshot": snapshot,
        "listen_expires_at": _format_optional_timestamp(listen_expires_at),
        "pause_expires_at": _format_optional_timestamp(pause_expires_at),
    }
    try:
        cache.set(cache_key, envelope, timeout=ttl_seconds)
    except Exception:
        logger.warning(
            "live_run_snapshot_cache_write_failed",
            extra={"test_execution_id": test_execution_id, "cache_key": cache_key},
            exc_info=True,
        )


_LIVE_EXECUTION_SELECT_RELATED: tuple[str, ...] = (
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
    "hosted_harness_job__fix_run",
    "hosted_harness_job__fix_run__issue_job__evidence_import__source_issue",
    "hosted_harness_job__run_group",
)


def _workspace_filter(workspace: Any, relation_prefix: str = "run_test") -> Q:
    prefix = f"{relation_prefix}__" if relation_prefix else ""
    if workspace is None:
        return Q(**{f"{prefix}workspace__isnull": True}) & (
            Q(hosted_harness_job__isnull=True)
            | Q(hosted_harness_job__workspace__isnull=True)
        )
    workspace_query = Q(**{f"{prefix}workspace": workspace})
    job_workspace_query = Q(hosted_harness_job__isnull=True) | Q(
        hosted_harness_job__workspace=workspace
    )
    if getattr(workspace, "is_default", False):
        workspace_query |= Q(
            **{
                f"{prefix}workspace__is_default": True,
                f"{prefix}workspace__organization_id": workspace.organization_id,
            }
        ) | Q(**{f"{prefix}workspace__isnull": True})
        job_workspace_query |= Q(
            hosted_harness_job__workspace__is_default=True,
            hosted_harness_job__workspace__organization_id=workspace.organization_id,
        ) | Q(hosted_harness_job__workspace__isnull=True)
    return workspace_query & job_workspace_query


def _load_projection_execution(
    test_execution_id: uuid.UUID | str,
) -> TestExecution | None:
    execution = (
        TestExecution.no_workspace_objects.select_related(
            "run_test",
            "hosted_harness_job",
        )
        .filter(id=test_execution_id, run_test__deleted=False)
        .first()
    )
    if execution is None:
        return None
    # Only join optional nullable relations whose FKs are actually set so common
    # runs avoid PostgreSQL planning a 14-table LEFT OUTER JOIN on every cold build.
    extra_relations: list[str] = []
    if execution.agent_definition_id is not None:
        extra_relations.append("agent_definition")
    if execution.agent_version_id is not None:
        extra_relations.append("agent_version")
    if execution.run_test.agent_version_id is not None:
        extra_relations.append("run_test__agent_version")
    job = _related_harness_job(execution)
    if job is not None:
        if job.environment_id is not None:
            extra_relations.extend(
                [
                    "hosted_harness_job__environment",
                    "hosted_harness_job__environment__environment_version",
                ]
            )
        if job.agent_version_id is not None:
            extra_relations.append("hosted_harness_job__agent_version")
        if job.environment_version_id is not None:
            extra_relations.append("hosted_harness_job__environment_version")
        if job.suite_version_id is not None:
            extra_relations.append("hosted_harness_job__suite_version")
        if job.fix_run_id is not None:
            extra_relations.extend(
                [
                    "hosted_harness_job__fix_run",
                    "hosted_harness_job__fix_run__issue_job__evidence_import__source_issue",
                ]
            )
        if job.run_group_id is not None:
            extra_relations.append("hosted_harness_job__run_group")
    if not extra_relations:
        return execution
    return (
        TestExecution.no_workspace_objects.select_related(
            "run_test",
            "hosted_harness_job",
            *extra_relations,
        )
        .filter(id=test_execution_id, run_test__deleted=False)
        .first()
    )


def scoped_live_execution(
    *,
    test_execution_id: uuid.UUID | str,
    organization: Any,
    workspace: Any,
    preload_relations: bool = True,
) -> TestExecution | None:
    """Load a single TestExecution scoped to the caller's organization and workspace."""
    if organization is None:
        return None
    queryset = TestExecution.no_workspace_objects.all()
    if preload_relations:
        queryset = queryset.select_related(*_LIVE_EXECUTION_SELECT_RELATED)
    else:
        queryset = queryset.only("id")
    return queryset.filter(
        _workspace_filter(workspace, "run_test"),
        id=test_execution_id,
        run_test__organization=organization,
        run_test__deleted=False,
    ).first()


def get_live_run_snapshot(
    execution: TestExecution,
    *,
    use_cache: bool = True,
    server_now: datetime | None = None,
) -> LiveRunSnapshot:
    """Return the live run snapshot, serving from per-run cache with a fresh server_now clock."""
    now = server_now or timezone.now()
    if not use_cache:
        snapshot, _ = _build_live_run_snapshot_with_expiry(execution, server_now=now)
        return snapshot

    execution_id_text = str(execution.id)
    epoch = _read_snapshot_epoch(execution_id_text)
    cache_key: str | None = live_run_snapshot_cache_key(execution_id_text, epoch=epoch)
    cached = _read_snapshot_cache(cache_key, execution_id_text, server_now=now)
    if cached is not None:
        return _overlay_cached_liveness(cached, execution_id_text, server_now=now)

    lock_key = live_run_snapshot_lock_key(execution_id_text, epoch=epoch)
    lock_token = uuid.uuid4().hex
    lock_status = _acquire_snapshot_lock(lock_key, lock_token, execution_id_text)
    if lock_status is False:
        deadline = time.monotonic() + _SNAPSHOT_LOCK_WAIT_BUDGET_SECONDS
        while time.monotonic() < deadline:
            time.sleep(_SNAPSHOT_LOCK_POLL_INTERVAL_SECONDS)
            current_epoch = _read_snapshot_epoch(execution_id_text)
            current_cache_key = live_run_snapshot_cache_key(
                execution_id_text, epoch=current_epoch
            )
            cached = _read_snapshot_cache(
                current_cache_key, execution_id_text, server_now=now
            )
            if cached is not None:
                return _overlay_cached_liveness(
                    cached, execution_id_text, server_now=now
                )
            if current_epoch != epoch:
                epoch = current_epoch
                cache_key = current_cache_key
                lock_key = live_run_snapshot_lock_key(execution_id_text, epoch=epoch)
            retry_status = _acquire_snapshot_lock(
                lock_key, lock_token, execution_id_text
            )
            if retry_status is True:
                lock_status = True
                break
            if retry_status is None:
                lock_status = None
                break

    try:
        if lock_status is True and cache_key is not None:
            cached = _read_snapshot_cache(cache_key, execution_id_text, server_now=now)
            if cached is not None:
                return _overlay_cached_liveness(
                    cached, execution_id_text, server_now=now
                )
        # Reload projection inputs after capturing the cache epoch so a commit between
        # caller scope lookup and epoch read cannot cache pre-commit state under the new epoch.
        fresh_execution = _load_projection_execution(execution.id)
        if fresh_execution is not None:
            projection_execution = fresh_execution
        else:
            projection_execution = execution
            cache_key = None

        snapshot, listen_expires_at = _build_live_run_snapshot_with_expiry(
            projection_execution, server_now=now
        )
        if cache_key is not None:
            run_status = snapshot["run"]["status"]
            ttl_seconds = (
                LIVE_RUN_SNAPSHOT_TERMINAL_TTL_SECONDS
                if run_status in TERMINAL_LIVE_RUN_STATUSES
                else LIVE_RUN_SNAPSHOT_ACTIVE_TTL_SECONDS
            )
            _write_snapshot_cache(
                cache_key,
                execution_id_text,
                snapshot,
                ttl_seconds,
                listen_expires_at=listen_expires_at,
            )
        return _overlay_cached_liveness(snapshot, execution_id_text, server_now=now)
    finally:
        if lock_status is True:
            _release_snapshot_lock(lock_key, lock_token, execution_id_text)


def build_live_run_snapshot(
    execution: TestExecution,
    *,
    server_now: datetime | None = None,
) -> LiveRunSnapshot:
    """Project the strictly read-only live snapshot for a TestExecution."""
    snapshot, _ = _build_live_run_snapshot_with_expiry(execution, server_now=server_now)
    return snapshot


def _build_live_run_snapshot_with_expiry(
    execution: TestExecution,
    *,
    server_now: datetime | None = None,
) -> tuple[LiveRunSnapshot, datetime | None]:
    now = server_now or timezone.now()
    job = _related_harness_job(execution)
    ordinal = max(
        1,
        user_executions()
        .filter(run_test_id=execution.run_test_id, created_at__lte=execution.created_at)
        .count(),
    )

    attempt = _latest_attempt(job) if job is not None else None
    is_voice_run = (
        _resolve_stage_type_for_run(execution=execution, job=job) == LiveStageType.CALL
    )
    event_projection = _project_attempt_events(job, attempt, is_voice=is_voice_run)
    must_pass_keys = _must_pass_scenario_keys(job)
    suite_docs_by_key = _pinned_scenario_docs(job) if job is not None else {}
    trial_sources = _load_trial_sources(
        execution, job, must_pass_keys, suite_docs_by_key=suite_docs_by_key
    )
    all_receipts = _load_job_receipts(job) if job is not None else []
    current_receipt_by_execution, current_receipt_by_registration = (
        _index_current_receipts(job, all_receipts, trial_sources)
        if job is not None
        else ({}, {})
    )

    run_status = derive_live_run_status(execution, job)
    eval_configs = _load_live_eval_configs_if_needed(execution, trial_sources)
    eval_specs: dict[str, EvalScoringSpec] = {}

    source_receipts = [
        _receipt_for_source(
            source,
            current_receipt_by_execution,
            current_receipt_by_registration,
        )
        for source in trial_sources
    ]
    missing_turn_call_ids: list[uuid.UUID] = []
    for source, receipt in zip(trial_sources, source_receipts, strict=True):
        if receipt is not None:
            raw_body = receipt.body if isinstance(receipt.body, Mapping) else {}
            raw_call = raw_body.get("call")
            call_payload = raw_call if isinstance(raw_call, Mapping) else None
            if (
                resolve_call_turn_count(
                    getattr(source.call_execution, "conversation_metrics_data", None),
                    call_payload,
                )
                is None
            ):
                missing_turn_call_ids.append(source.call_execution.id)
        elif job is None and source.call_execution.status in {
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.CANCELLED,
            CallExecution.CallStatus.FAILED,
        }:
            if (
                resolve_call_turn_count(
                    getattr(source.call_execution, "conversation_metrics_data", None),
                    None,
                )
                is None
            ):
                missing_turn_call_ids.append(source.call_execution.id)
    fallback_turns = fallback_transcript_turn_counts(
        missing_turn_call_ids,
        voice_call_ids=frozenset(missing_turn_call_ids)
        if is_voice_run
        else frozenset(),
    )

    trials: list[LiveTrialRow] = []
    for source, receipt in zip(trial_sources, source_receipts, strict=True):
        trial_events = event_projection.by_scenario_key.get(source.scenario_key)
        trials.append(
            _project_trial_row(
                source=source,
                receipt=receipt,
                trial_events=trial_events,
                run_status=run_status,
                job=job,
                eval_configs=eval_configs,
                eval_specs=eval_specs,
                fallback_turn_count=fallback_turns.get(source.call_execution.id, 0),
            )
        )

    counts, critical = _compute_counts_and_critical(trials)
    agent = _resolve_agent(
        execution=execution,
        job=job,
        observed_multi_agent=event_projection.observed_multi_agent,
    )
    versions = _resolve_versions(execution, job)
    stop, stops = _resolve_stops(job)
    resume = _resolve_resume(execution, job, trial_sources, all_receipts, trials=trials)
    pause = _resolve_pause(run_status, event_projection, now)
    epoch = _resolve_epoch(job)
    group = _resolve_group(job)
    listen_live, listen_expires_at = _resolve_listen_live(
        agent=agent,
        run_status=run_status,
        trials=trials,
        events_by_key=event_projection.by_scenario_key,
        server_now=now,
    )

    started_at = _resolve_run_started_at(execution, job, run_status, trials)
    ended_at = _resolve_run_ended_at(execution, job, run_status)

    snapshot: LiveRunSnapshot = {
        "cursor": event_projection.cursor,
        "server_now": _format_timestamp(now),
        "run": {
            "test_execution_id": str(execution.id),
            "run_test_id": str(execution.run_test_id),
            "environment_id": (
                str(job.environment_id)
                if job is not None and job.environment_id is not None
                else None
            ),
            "ordinal": ordinal,
            "status": run_status.value,
            "started_at": _format_optional_timestamp(started_at),
            "ended_at": _format_optional_timestamp(ended_at),
            "last_event_at": _format_optional_timestamp(event_projection.last_event_at),
            "agent": agent,
            "versions": versions,
            "counts": counts,
            "critical": critical,
            "pause": pause,
            "stop": stop,
            "stops": stops,
            "resume": resume,
            "epoch": epoch,
            "group": group,
            "listen_live": listen_live,
        },
        "trials": trials,
    }
    return snapshot, listen_expires_at


def derive_live_run_status(
    execution: TestExecution,
    job: HostedHarnessJob | None,
) -> LiveRunStatus:
    """Derive LiveRunStatus from job state, cancel confirmation, and failure domain."""
    if job is None:
        return _derive_classic_run_status(execution)

    job_state = job.state
    current_cancel_status = cancel_status(job)

    if job_state == HostedHarnessJob.State.COMPLETED:
        return LiveRunStatus.COMPLETED

    if current_cancel_status == RunStopRecord.Status.CLEANUP_FAILED.value:
        return LiveRunStatus.CLEANUP_FAILED

    if job_state == HostedHarnessJob.State.CANCELED:
        return derive_canceled_live_run_status(job)

    if job_state == HostedHarnessJob.State.FAILED:
        failure = job.failure if isinstance(job.failure, Mapping) else {}
        failure_domain = str(failure.get("domain") or "").strip().lower()
        if failure_domain in PLATFORM_FAILURE_DOMAINS:
            return LiveRunStatus.INTERRUPTED
        return LiveRunStatus.FAILED

    if job.cancel_requested_at is not None:
        return LiveRunStatus.STOP_REQUESTED

    if job_state in _QUEUED_JOB_STATES:
        return LiveRunStatus.QUEUED

    return LiveRunStatus.RUNNING


def _derive_classic_run_status(execution: TestExecution) -> LiveRunStatus:
    mapping: dict[str, LiveRunStatus] = {
        TestExecution.ExecutionStatus.PENDING.value: LiveRunStatus.QUEUED,
        TestExecution.ExecutionStatus.RUNNING.value: LiveRunStatus.RUNNING,
        TestExecution.ExecutionStatus.EVALUATING.value: LiveRunStatus.RUNNING,
        TestExecution.ExecutionStatus.CANCELLING.value: LiveRunStatus.STOP_REQUESTED,
        TestExecution.ExecutionStatus.CANCELLED.value: LiveRunStatus.STOPPED,
        TestExecution.ExecutionStatus.COMPLETED.value: LiveRunStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED.value: LiveRunStatus.FAILED,
    }
    return mapping.get(str(execution.status), LiveRunStatus.RUNNING)


def _related_harness_job(execution: TestExecution) -> HostedHarnessJob | None:
    try:
        return execution.hosted_harness_job
    except ObjectDoesNotExist:
        return None


def _latest_attempt(job: HostedHarnessJob) -> HostedHarnessAttempt | None:
    return (
        HostedHarnessAttempt.no_workspace_objects.filter(job_id=job.id)
        .order_by("-attempt_number")
        .first()
    )


def _is_prior_cycle_attempt(
    job: HostedHarnessJob | None,
    attempt: HostedHarnessAttempt,
) -> bool:
    if job is None or not isinstance(job.payload, Mapping):
        return False
    metadata = job.payload.get("metadata")
    if not isinstance(metadata, Mapping):
        return False
    cycle_start = metadata.get("attempt_cycle_start")
    return type(cycle_start) is int and attempt.attempt_number < cycle_start


def _pending_rerun_keys_for_attempt(
    job: HostedHarnessJob | None,
    attempt: HostedHarnessAttempt,
) -> frozenset[str]:
    if job is None or not isinstance(job.payload, Mapping):
        return frozenset()
    metadata = job.payload.get("metadata")
    if not isinstance(metadata, Mapping):
        return frozenset()
    rerun_keys = metadata.get(RERUN_EXECUTION_KEYS)
    cycle_start = metadata.get("attempt_cycle_start")
    if (
        not isinstance(rerun_keys, list)
        or not rerun_keys
        or type(cycle_start) is not int
        or attempt.attempt_number >= cycle_start
    ):
        return frozenset()
    return frozenset(key for key in rerun_keys if isinstance(key, str) and key)


def _project_attempt_events(
    job: HostedHarnessJob | None,
    attempt: HostedHarnessAttempt | None,
    *,
    is_voice: bool = False,
) -> _EventProjection:
    if attempt is None:
        return _EventProjection(
            cursor="",
            last_event_at=None,
            by_scenario_key={},
            observed_multi_agent=False,
        )

    attempt_events = HostedHarnessEvent.no_workspace_objects.filter(
        attempt_id=attempt.id,
        accepted=True,
    )
    # Read last_guest_event_at when present on the model; never fall back to heartbeat_at
    # because the platform's 15s gateway poll refreshes heartbeat_at independently of guest liveness.
    last_event_at = getattr(attempt, "last_guest_event_at", None)
    if last_event_at is None:
        last_event_at = attempt_events.aggregate(last_emitted_at=Max("emitted_at"))[
            "last_emitted_at"
        ]

    by_scenario_key: dict[str, _TrialEventState] = {}
    observed_multi_agent = False
    excluded_rerun_keys = _pending_rerun_keys_for_attempt(job, attempt)
    prior_cycle_attempt = _is_prior_cycle_attempt(job, attempt)
    pause_tracker = ProviderPauseTracker()

    # Project only needed JSONB keys for high-volume turn events so snapshot rebuilds
    # avoid deserializing full utterance text and tool_calls payloads.
    event_rows = list(
        attempt_events.filter(event_type__in=_LIVE_VIEW_EVENT_TYPES)
        .order_by(F("live_seq").asc(nulls_last=True), "sequence")
        .annotate(
            _payload_scenario_key=KeyTextTransform("scenario_key", "payload"),
            _payload_turn=KeyTextTransform("turn", "payload"),
            _payload_role=KeyTextTransform("role", "payload"),
            _payload_handoff=KeyTextTransform("handoff", "payload"),
            _small_payload=Case(
                When(
                    event_type__in=_FULL_PAYLOAD_PROJECTION_EVENT_TYPES,
                    then="payload",
                ),
                default=Value(None, output_field=JSONField()),
                output_field=JSONField(),
            ),
        )
        .values_list(
            "event_type",
            "emitted_at",
            "_payload_scenario_key",
            "_payload_turn",
            "_payload_role",
            "_payload_handoff",
            "_small_payload",
        )
    )
    for (
        event_type,
        emitted_at,
        raw_scenario_key,
        turn_number,
        turn_role,
        turn_handoff,
        small_payload,
    ) in event_rows:
        if not prior_cycle_attempt and pause_tracker.observe(
            event_type=event_type,
            emitted_at=emitted_at,
            payload=small_payload,
        ):
            continue
        if event_type == LiveViewEventType.SCENARIO_TURN.value and (
            turn_handoff is not None or turn_role == LiveTurnRole.WORKER.value
        ):
            observed_multi_agent = True
        if (
            not isinstance(raw_scenario_key, str)
            or not raw_scenario_key
            or raw_scenario_key in excluded_rerun_keys
        ):
            continue

        trial_state = by_scenario_key.setdefault(raw_scenario_key, _TrialEventState())
        if event_type == LiveViewEventType.SCENARIO_STARTED.value:
            trial_state.started = True
            trial_state.grading = False
            if trial_state.started_at is None:
                trial_state.started_at = emitted_at
        elif event_type == LiveViewEventType.SCENARIO_RETRIED.value:
            trial_state.started = True
            trial_state.connected = False
            trial_state.grading = False
            trial_state.turn_indices.clear()
            trial_state.fallback_turn_count = 0
            trial_state.has_monitor = False
            trial_state.monitor_expires_at = None
        elif event_type == LiveViewEventType.CALL_CONNECTED.value:
            trial_state.started = True
            trial_state.connected = True
            if trial_state.started_at is None:
                trial_state.started_at = emitted_at
        elif event_type == LiveViewEventType.SCENARIO_TURN.value:
            trial_state.started = True
            if trial_state.started_at is None:
                trial_state.started_at = emitted_at
            normalized_turn_role = (
                turn_role.strip().lower() if isinstance(turn_role, str) else ""
            )
            if not is_voice or normalized_turn_role in VOICE_AGENT_TURN_ROLES:
                if (
                    isinstance(turn_number, str)
                    and turn_number.isascii()
                    and turn_number.isdigit()
                ):
                    trial_state.turn_indices.add(int(turn_number))
                else:
                    trial_state.fallback_turn_count += 1
        elif event_type == LiveViewEventType.SCENARIO_GRADING.value:
            trial_state.started = True
            trial_state.grading = True
        elif event_type == LiveViewEventType.CALL_MONITOR.value:
            if (
                isinstance(small_payload, Mapping)
                and small_payload.get("provider") in _CALL_MONITOR_PROVIDERS
            ):
                incoming_expiry = _parse_timestamp(small_payload.get("expires_at"))
                if not trial_state.has_monitor:
                    trial_state.has_monitor = True
                    trial_state.monitor_expires_at = incoming_expiry
                elif incoming_expiry is None:
                    trial_state.monitor_expires_at = None
                elif (
                    trial_state.monitor_expires_at is not None
                    and incoming_expiry > trial_state.monitor_expires_at
                ):
                    trial_state.monitor_expires_at = incoming_expiry

    cursor = _resolve_live_cursor(
        job=job,
        attempt=attempt,
        attempt_live_event_count=len(event_rows),
    )
    return _EventProjection(
        cursor=cursor,
        last_event_at=last_event_at,
        by_scenario_key=by_scenario_key,
        observed_multi_agent=observed_multi_agent,
        active_pauses=pause_tracker.active_pauses(),
    )


def _resolve_live_cursor(
    *,
    job: HostedHarnessJob | None,
    attempt: HostedHarnessAttempt,
    attempt_live_event_count: int,
) -> str:
    # Prefer the platform-assigned contiguous per-run live sequence counter when present on the job.
    raw_seq = getattr(job, "live_event_seq", None) if job is not None else None
    if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq > 0:
        return str(raw_seq)
    if job is not None and attempt.attempt_number > 1:
        total_live_events = HostedHarnessEvent.no_workspace_objects.filter(
            attempt__job_id=job.id,
            accepted=True,
            event_type__in=_LIVE_VIEW_EVENT_TYPES,
        ).count()
        return str(total_live_events) if total_live_events > 0 else ""
    return str(attempt_live_event_count) if attempt_live_event_count > 0 else ""


def _must_pass_scenario_keys(job: HostedHarnessJob | None) -> frozenset[str]:
    if job is None or not job.suite_version_id:
        return frozenset()
    members = HarnessSuiteMember.no_workspace_objects.filter(
        suite_version_id=job.suite_version_id
    ).values_list("scenario_key", "content")
    return frozenset(
        scenario_key
        for scenario_key, content in members
        if isinstance(content, Mapping) and content.get("must_pass") is True
    )


def _load_trial_sources(
    execution: TestExecution,
    job: HostedHarnessJob | None,
    must_pass_keys: frozenset[str],
    *,
    suite_docs_by_key: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[_TrialSource]:
    docs_map = suite_docs_by_key or {}
    if job is not None:
        # Use values_list rather than full ORM hydration to avoid instantiating
        # thousands of related model objects on 500-trial cold snapshot rebuilds.
        execution_rows = list(
            HostedHarnessExecution.no_workspace_objects.filter(
                job_id=job.id,
                call_execution__deleted=False,
            )
            .order_by(
                "source_scenario__number",
                "source_scenario__scenario_key",
                "trial_index",
                "execution_key",
            )
            .values_list(
                "id",
                "execution_key",
                "trial_index",
                "source_scenario__id",
                "source_scenario__scenario_id",
                "source_scenario__scenario_key",
                "source_scenario__name",
                "source_scenario__persona",
                "source_scenario__coverage",
                "call_execution__id",
                "call_execution__scenario_id",
                "call_execution__status",
                "call_execution__call_metadata",
                "call_execution__eval_outputs",
                "call_execution__started_at",
                "call_execution__ended_at",
                "call_execution__completed_at",
                "call_execution__ended_reason",
                "call_execution__scenario__name",
                "call_execution__scenario__scenario_type",
                "call_execution__scenario__dataset_id",
                "call_execution__scenario__metadata",
                "call_execution__conversation_metrics_data",
            )[:MAX_LIVE_VIEW_TRIALS]
        )
        if execution_rows:
            return [
                _trial_source_from_execution_row(row, must_pass_keys, docs_map)
                for row in execution_rows
            ]

        registration_rows = list(
            HostedHarnessScenario.no_workspace_objects.filter(
                job_id=job.id,
                call_execution__isnull=False,
                call_execution__deleted=False,
            )
            .order_by("number", "scenario_key")
            .values_list(
                "id",
                "scenario_id",
                "scenario_key",
                "name",
                "persona",
                "coverage",
                "call_execution__id",
                "call_execution__scenario_id",
                "call_execution__status",
                "call_execution__call_metadata",
                "call_execution__eval_outputs",
                "call_execution__started_at",
                "call_execution__ended_at",
                "call_execution__completed_at",
                "call_execution__ended_reason",
                "call_execution__scenario__name",
                "call_execution__scenario__scenario_type",
                "call_execution__scenario__dataset_id",
                "call_execution__scenario__metadata",
                "call_execution__conversation_metrics_data",
            )[:MAX_LIVE_VIEW_TRIALS]
        )
        if registration_rows:
            return [
                _trial_source_from_registration_row(row, must_pass_keys, docs_map)
                for row in registration_rows
            ]

    call_rows = list(
        CallExecution.no_workspace_objects.filter(
            test_execution_id=execution.id,
            deleted=False,
        )
        .order_by("created_at", "id")
        .values_list(
            "id",
            "scenario_id",
            "status",
            "call_metadata",
            "eval_outputs",
            "started_at",
            "ended_at",
            "completed_at",
            "ended_reason",
            "scenario__name",
            "scenario__scenario_type",
            "scenario__dataset_id",
            "scenario__metadata",
            "conversation_metrics_data",
        )[:MAX_LIVE_VIEW_TRIALS]
    )
    return [
        _trial_source_from_call_row(row, must_pass_keys, docs_map) for row in call_rows
    ]


def _trial_source_from_execution_row(
    row: tuple[Any, ...],
    must_pass_keys: frozenset[str],
    suite_docs_by_key: Mapping[str, Mapping[str, Any]] | None = None,
) -> _TrialSource:
    (
        execution_id,
        execution_key,
        trial_index,
        source_scenario_id,
        linked_scenario_id,
        source_scenario_key,
        source_scenario_name,
        source_scenario_persona,
        source_scenario_coverage,
        call_id,
        call_scenario_id,
        call_status,
        call_metadata,
        call_eval_outputs,
        call_started_at,
        call_ended_at,
        call_completed_at,
        call_ended_reason,
        call_scenario_name,
        call_scenario_type,
        call_scenario_dataset_id,
        call_scenario_metadata,
        call_conversation_metrics_data,
    ) = row
    call_execution = _CallSnapshotRow(
        id=call_id,
        scenario_id=call_scenario_id,
        status=call_status,
        call_metadata=call_metadata,
        eval_outputs=call_eval_outputs,
        started_at=call_started_at,
        ended_at=call_ended_at,
        completed_at=call_completed_at,
        ended_reason=call_ended_reason,
        scenario_metadata=call_scenario_metadata,
        conversation_metrics_data=call_conversation_metrics_data,
    )
    suite_doc = (suite_docs_by_key or {}).get(source_scenario_key) or (
        suite_docs_by_key or {}
    ).get(execution_key)
    scenario_name = resolve_call_scenario_name(
        source_scenario_name=source_scenario_name,
        call_scenario_name=call_scenario_name if call_scenario_id else None,
        call_scenario_type=call_scenario_type if call_scenario_id else None,
        call_scenario_dataset_id=call_scenario_dataset_id if call_scenario_id else None,
        has_harness_source=True,
        scenario_key=source_scenario_key,
        suite_doc=suite_doc,
        scenario_metadata=call_scenario_metadata,
        call_metadata=call_metadata,
        max_length=_MAX_SCENARIO_NAME_LENGTH,
    )
    return _TrialSource(
        call_execution=call_execution,
        scenario_id=linked_scenario_id or source_scenario_id,
        scenario_key=execution_key,
        case_key=source_scenario_key,
        scenario_name=scenario_name,
        persona_label=_extract_persona_label(source_scenario_persona, call_execution),
        trial_index=max(1, int(trial_index or 1)),
        critical=_is_critical_trial(
            case_key=source_scenario_key,
            coverage=source_scenario_coverage,
            call_metadata=call_metadata,
            must_pass_keys=must_pass_keys,
        ),
        execution_id=execution_id,
        registration_id=source_scenario_id,
    )


def _trial_source_from_registration_row(
    row: tuple[Any, ...],
    must_pass_keys: frozenset[str],
    suite_docs_by_key: Mapping[str, Mapping[str, Any]] | None = None,
) -> _TrialSource:
    (
        registration_id,
        linked_scenario_id,
        registration_key,
        registration_name,
        registration_persona,
        registration_coverage,
        call_id,
        call_scenario_id,
        call_status,
        call_metadata,
        call_eval_outputs,
        call_started_at,
        call_ended_at,
        call_completed_at,
        call_ended_reason,
        call_scenario_name,
        call_scenario_type,
        call_scenario_dataset_id,
        call_scenario_metadata,
        call_conversation_metrics_data,
    ) = row
    call_execution = _CallSnapshotRow(
        id=call_id,
        scenario_id=call_scenario_id,
        status=call_status,
        call_metadata=call_metadata,
        eval_outputs=call_eval_outputs,
        started_at=call_started_at,
        ended_at=call_ended_at,
        completed_at=call_completed_at,
        ended_reason=call_ended_reason,
        scenario_metadata=call_scenario_metadata,
        conversation_metrics_data=call_conversation_metrics_data,
    )
    scenario_name = resolve_call_scenario_name(
        source_scenario_name=registration_name,
        call_scenario_name=call_scenario_name if call_scenario_id else None,
        call_scenario_type=call_scenario_type if call_scenario_id else None,
        call_scenario_dataset_id=call_scenario_dataset_id if call_scenario_id else None,
        has_harness_source=True,
        scenario_key=registration_key,
        suite_doc=(suite_docs_by_key or {}).get(registration_key),
        scenario_metadata=call_scenario_metadata,
        call_metadata=call_metadata,
        max_length=_MAX_SCENARIO_NAME_LENGTH,
    )
    return _TrialSource(
        call_execution=call_execution,
        scenario_id=linked_scenario_id or registration_id,
        scenario_key=registration_key,
        case_key=registration_key,
        scenario_name=scenario_name,
        persona_label=_extract_persona_label(registration_persona, call_execution),
        trial_index=1,
        critical=_is_critical_trial(
            case_key=registration_key,
            coverage=registration_coverage,
            call_metadata=call_metadata,
            must_pass_keys=must_pass_keys,
        ),
        execution_id=None,
        registration_id=registration_id,
    )


def _trial_source_from_call_row(
    row: tuple[Any, ...],
    must_pass_keys: frozenset[str],
    suite_docs_by_key: Mapping[str, Mapping[str, Any]] | None = None,
) -> _TrialSource:
    (
        call_id,
        call_scenario_id,
        call_status,
        call_metadata,
        call_eval_outputs,
        call_started_at,
        call_ended_at,
        call_completed_at,
        call_ended_reason,
        call_scenario_name,
        call_scenario_type,
        call_scenario_dataset_id,
        call_scenario_metadata,
        call_conversation_metrics_data,
    ) = row
    call_execution = _CallSnapshotRow(
        id=call_id,
        scenario_id=call_scenario_id,
        status=call_status,
        call_metadata=call_metadata,
        eval_outputs=call_eval_outputs,
        started_at=call_started_at,
        ended_at=call_ended_at,
        completed_at=call_completed_at,
        ended_reason=call_ended_reason,
        scenario_metadata=call_scenario_metadata,
        conversation_metrics_data=call_conversation_metrics_data,
    )
    metadata = call_metadata if isinstance(call_metadata, Mapping) else {}
    scenario_key = str(metadata.get("harness_scenario_key") or call_id)[:255]
    suite_doc = (suite_docs_by_key or {}).get(scenario_key)
    scenario_name = resolve_call_scenario_name(
        source_scenario_name=None,
        call_scenario_name=call_scenario_name if call_scenario_id else None,
        call_scenario_type=call_scenario_type if call_scenario_id else None,
        call_scenario_dataset_id=call_scenario_dataset_id if call_scenario_id else None,
        has_harness_source=suite_doc is not None,
        scenario_key=scenario_key,
        suite_doc=suite_doc,
        scenario_metadata=call_scenario_metadata,
        call_metadata=call_metadata,
        max_length=_MAX_SCENARIO_NAME_LENGTH,
    )
    raw_trial_index = metadata.get("harness_trial_index")
    trial_index = (
        raw_trial_index
        if isinstance(raw_trial_index, int)
        and not isinstance(raw_trial_index, bool)
        and raw_trial_index >= 1
        else 1
    )
    return _TrialSource(
        call_execution=call_execution,
        scenario_id=call_scenario_id,
        scenario_key=scenario_key,
        case_key=scenario_key,
        scenario_name=scenario_name,
        persona_label=_extract_persona_label(None, call_execution),
        trial_index=trial_index,
        critical=_is_critical_trial(
            case_key=scenario_key,
            coverage=None,
            call_metadata=metadata,
            must_pass_keys=must_pass_keys,
        ),
        execution_id=None,
        registration_id=None,
    )


def _is_critical_trial(
    *,
    case_key: str,
    coverage: Any,
    call_metadata: Any,
    must_pass_keys: frozenset[str],
) -> bool:
    if case_key in must_pass_keys:
        return True
    if isinstance(coverage, Mapping) and coverage.get("must_pass") is True:
        return True
    if isinstance(call_metadata, Mapping) and call_metadata.get("must_pass") is True:
        return True
    return False


def _extract_persona_label(
    authored_persona: Any,
    call_execution: _CallProjectionRow,
) -> str | None:
    metadata = (
        call_execution.call_metadata
        if isinstance(call_execution.call_metadata, Mapping)
        else {}
    )
    if metadata.get(STARTED_BY_KEY) == STARTED_BY_TASK:
        return None
    raw_scenario_metadata = (
        call_execution.scenario_metadata
        if isinstance(call_execution, _CallSnapshotRow)
        else (call_execution.scenario.metadata if call_execution.scenario_id else None)
    )
    scenario_metadata = (
        raw_scenario_metadata if isinstance(raw_scenario_metadata, Mapping) else {}
    )
    for candidate in (
        authored_persona,
        metadata.get("persona"),
        scenario_metadata.get("persona"),
    ):
        label = _persona_label_from_value(candidate)
        if label:
            return label[:_MAX_PERSONA_LABEL_LENGTH]
    return None


def _persona_label_from_value(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    if isinstance(value, Mapping):
        for key in ("name", "persona", "label", "title"):
            raw = value.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


def _load_job_receipts(job: HostedHarnessJob) -> list[HostedHarnessReceipt]:
    return list(
        HostedHarnessReceipt.no_workspace_objects.filter(job_id=job.id)
        .only(
            "id",
            "execution_id",
            "scenario_id",
            "attempt_number",
            "status",
            "body",
            "created_at",
        )
        .order_by("attempt_number", "created_at", "id")
    )


def _index_current_receipts(
    job: HostedHarnessJob,
    receipts: Sequence[HostedHarnessReceipt],
    trial_sources: Sequence[_TrialSource],
) -> tuple[
    dict[uuid.UUID, HostedHarnessReceipt], dict[uuid.UUID, HostedHarnessReceipt]
]:
    execution_keys_by_id = {
        source.execution_id: source.scenario_key
        for source in trial_sources
        if source.execution_id is not None
    }
    by_execution: dict[uuid.UUID, HostedHarnessReceipt] = {}
    by_registration: dict[uuid.UUID, HostedHarnessReceipt] = {}
    for receipt in receipts:
        execution_key = (
            execution_keys_by_id.get(receipt.execution_id)
            if receipt.execution_id is not None
            else None
        )
        if not _is_current_receipt(job, receipt, execution_key):
            continue
        if receipt.execution_id is not None:
            by_execution[receipt.execution_id] = receipt
        elif receipt.scenario_id is not None:
            by_registration[receipt.scenario_id] = receipt
    return by_execution, by_registration


def _is_current_receipt(
    job: HostedHarnessJob,
    receipt: HostedHarnessReceipt,
    execution_key: str | None,
) -> bool:
    metadata = job.payload.get("metadata") if isinstance(job.payload, Mapping) else None
    metadata_map = metadata if isinstance(metadata, Mapping) else {}
    rerun_keys = metadata_map.get(RERUN_EXECUTION_KEYS)
    if not rerun_keys:
        if job.current_attempt_number == 0:
            return receipt.attempt_number in (0, 1)
        return receipt.attempt_number == job.current_attempt_number
    cycle_start = metadata_map.get("attempt_cycle_start")
    minimum_attempt = max(
        job.current_attempt_number,
        cycle_start if type(cycle_start) is int else 0,
    )
    if execution_key in rerun_keys and receipt.attempt_number < minimum_attempt:
        return False
    return True


def _receipt_for_source(
    source: _TrialSource,
    by_execution: Mapping[uuid.UUID, HostedHarnessReceipt],
    by_registration: Mapping[uuid.UUID, HostedHarnessReceipt],
) -> HostedHarnessReceipt | None:
    if source.execution_id is not None and source.execution_id in by_execution:
        return by_execution[source.execution_id]
    if source.registration_id is not None and source.registration_id in by_registration:
        return by_registration[source.registration_id]
    return None


def _load_live_eval_configs_if_needed(
    execution: TestExecution,
    trial_sources: Sequence[_TrialSource],
) -> dict[str, SimulateEvalConfig]:
    has_eval_outputs = any(
        bool(source.call_execution.eval_outputs) for source in trial_sources
    )
    if not has_eval_outputs:
        return {}
    return {
        str(config.id): config
        for config in SimulateEvalConfig.objects.filter(
            run_test_id=execution.run_test_id,
            deleted=False,
        )
    }


def _project_trial_row(
    *,
    source: _TrialSource,
    receipt: HostedHarnessReceipt | None,
    trial_events: _TrialEventState | None,
    run_status: LiveRunStatus,
    job: HostedHarnessJob | None,
    eval_configs: dict[str, SimulateEvalConfig],
    eval_specs: dict[str, EvalScoringSpec],
    fallback_turn_count: int = 0,
) -> LiveTrialRow:
    call_execution = source.call_execution
    call_metadata = (
        call_execution.call_metadata
        if isinstance(call_execution.call_metadata, Mapping)
        else {}
    )
    is_terminal_run = run_status in TERMINAL_LIVE_RUN_STATUSES

    if receipt is not None:
        state, verdict, ended_reason, started_at, ended_at, turn_count = (
            _project_from_receipt(
                receipt=receipt,
                call_execution=call_execution,
                call_metadata=call_metadata,
                trial_events=trial_events,
                run_status=run_status,
                job=job,
                eval_configs=eval_configs,
                eval_specs=eval_specs,
                fallback_turn_count=fallback_turn_count,
            )
        )
    else:
        state, verdict, ended_reason, started_at, ended_at, turn_count = (
            _project_without_receipt(
                call_execution=call_execution,
                trial_events=trial_events,
                run_status=run_status,
                is_terminal_run=is_terminal_run,
                job=job,
                eval_configs=eval_configs,
                eval_specs=eval_specs,
                fallback_turn_count=fallback_turn_count,
            )
        )

    attempt_number = _resolve_trial_attempt_number(
        source=source,
        receipt=receipt,
        trial_events=trial_events,
        job=job,
    )
    return {
        "call_execution_id": str(call_execution.id),
        "scenario_id": str(source.scenario_id) if source.scenario_id else None,
        "scenario_key": source.scenario_key,
        "scenario_name": source.scenario_name,
        "persona_label": source.persona_label,
        "trial_index": source.trial_index,
        "attempt_number": attempt_number,
        "critical": source.critical,
        "state": state.value,
        "verdict": verdict.value if verdict is not None else None,
        "ended_reason": ended_reason,
        "started_at": _format_optional_timestamp(started_at),
        "ended_at": _format_optional_timestamp(ended_at),
        "turn_count": max(0, turn_count),
    }


def _resolve_trial_attempt_number(
    *,
    source: _TrialSource,
    receipt: HostedHarnessReceipt | None,
    trial_events: _TrialEventState | None,
    job: HostedHarnessJob | None,
) -> int:
    if receipt is not None:
        return max(1, int(receipt.attempt_number or 1))
    if job is None:
        return 1
    current_attempt_number = max(1, int(job.current_attempt_number or 1))
    if current_attempt_number <= 1:
        return 1
    raw_metadata = (
        job.payload.get("metadata") if isinstance(job.payload, Mapping) else None
    )
    metadata: Mapping[str, Any] = (
        raw_metadata if isinstance(raw_metadata, Mapping) else {}
    )
    raw_rerun_keys = metadata.get(RERUN_EXECUTION_KEYS)
    rerun_keys = (
        {key for key in raw_rerun_keys if isinstance(key, str) and key}
        if isinstance(raw_rerun_keys, list)
        else set()
    )
    if source.scenario_key in rerun_keys:
        return current_attempt_number
    if not rerun_keys and trial_events is not None and trial_events.started:
        return current_attempt_number
    return 1


def _project_from_receipt(
    *,
    receipt: HostedHarnessReceipt,
    call_execution: _CallProjectionRow,
    call_metadata: Mapping[str, Any],
    trial_events: _TrialEventState | None,
    run_status: LiveRunStatus,
    job: HostedHarnessJob | None,
    eval_configs: dict[str, SimulateEvalConfig],
    eval_specs: dict[str, EvalScoringSpec],
    fallback_turn_count: int = 0,
) -> tuple[
    LiveTrialState,
    LiveTrialVerdict | None,
    LiveTrialEndedReason | None,
    datetime | None,
    datetime | None,
    int,
]:
    receipt_status = str(receipt.status or "").strip().lower()
    body = receipt.body if isinstance(receipt.body, Mapping) else {}
    call_payload = body.get("call") if isinstance(body.get("call"), Mapping) else None
    failure = body.get("failure") if isinstance(body.get("failure"), Mapping) else None
    failure_code = (
        str(failure.get("code") or "").strip().lower() if failure is not None else ""
    )
    failure_domain = (
        str(failure.get("domain") or "").strip().lower() if failure is not None else ""
    )
    harness_outcome = (
        str(call_metadata.get("harness_outcome_status") or "").strip().lower()
    )

    has_started = (
        call_payload is not None
        or (trial_events is not None and trial_events.started)
        or call_execution.started_at is not None
    )
    started_at = (
        call_execution.started_at
        or (
            _parse_timestamp(call_payload.get("started_at"))
            if call_payload is not None
            else None
        )
        or (trial_events.started_at if trial_events is not None else None)
    )
    ended_at = (
        call_execution.ended_at
        or call_execution.completed_at
        or (
            _parse_timestamp(call_payload.get("ended_at"))
            if call_payload is not None
            else None
        )
        or receipt.created_at
    )
    resolved_turn_count = resolve_call_turn_count(
        getattr(call_execution, "conversation_metrics_data", None),
        call_payload,
    )
    turn_count = (
        resolved_turn_count if resolved_turn_count is not None else fallback_turn_count
    )

    if receipt_status == _ReceiptStatus.SKIPPED.value:
        skip_code = (
            LiveEndedReasonCode.USER_CANCELED.value
            if _is_canceled_run(job, run_status)
            else LiveEndedReasonCode.SKIPPED.value
        )
        return (
            LiveTrialState.NOT_STARTED,
            None,
            resolve_live_ended_reason(
                code=skip_code,
                domain=FailureDomain.PLATFORM_SYNC.value,
            ),
            None,
            None,
            0,
        )

    if (
        receipt_status == _ReceiptStatus.ERRORED.value
        and failure_code in STOP_CANCEL_FAILURE_CODES
    ):
        state = (
            LiveTrialState.INTERRUPTED if has_started else LiveTrialState.NOT_STARTED
        )
        return (
            state,
            None,
            resolve_live_ended_reason(
                code=failure_code,
                domain=failure_domain or FailureDomain.PLATFORM_SYNC.value,
            ),
            started_at if has_started else None,
            ended_at if has_started else None,
            turn_count if has_started else 0,
        )

    if receipt_status == _ReceiptStatus.ERRORED.value:
        resolved_domain = failure_domain or FailureDomain.INFRASTRUCTURE.value
        if resolved_domain == FailureDomain.AGENT.value:
            return (
                LiveTrialState.DONE,
                LiveTrialVerdict.FAILED,
                resolve_live_ended_reason(
                    code=failure_code or LiveEndedReasonCode.AGENT_ERROR.value,
                    domain=FailureDomain.AGENT.value,
                ),
                started_at,
                ended_at,
                turn_count,
            )
        if resolved_domain in _COMPLETED_UNSCORABLE_DOMAINS and bool(call_payload):
            return (
                LiveTrialState.DONE,
                LiveTrialVerdict.UNMEASURED,
                resolve_live_ended_reason(
                    code=failure_code or LiveEndedReasonCode.GRADING_FAILED.value,
                    domain=resolved_domain,
                ),
                started_at,
                ended_at,
                turn_count,
            )
        return (
            LiveTrialState.INTERRUPTED,
            None,
            resolve_live_ended_reason(
                code=failure_code or LiveEndedReasonCode.UNKNOWN_FAILURE.value,
                domain=resolved_domain,
            ),
            started_at if has_started else None,
            ended_at,
            turn_count,
        )

    verdict = _resolve_scored_receipt_verdict(
        receipt_status=receipt_status,
        harness_outcome=harness_outcome,
        failure_domain=failure_domain,
        call_execution=call_execution,
        eval_configs=eval_configs,
        eval_specs=eval_specs,
    )
    ended_reason: LiveTrialEndedReason | None = None
    if failure is not None:
        ended_reason = resolve_live_ended_reason(
            code=failure_code,
            domain=failure_domain or FailureDomain.AGENT.value,
        )
    elif (
        verdict == LiveTrialVerdict.UNMEASURED
        and call_metadata.get("harness_grading_status") == "failed"
    ):
        ended_reason = resolve_live_ended_reason(
            code=LiveEndedReasonCode.GRADING_INCOMPLETE.value,
            domain=FailureDomain.GRADING.value,
        )
    return (
        LiveTrialState.DONE,
        verdict,
        ended_reason,
        started_at,
        ended_at,
        turn_count,
    )


def _resolve_scored_receipt_verdict(
    *,
    receipt_status: str,
    harness_outcome: str,
    failure_domain: str,
    call_execution: _CallProjectionRow,
    eval_configs: dict[str, SimulateEvalConfig],
    eval_specs: dict[str, EvalScoringSpec],
) -> LiveTrialVerdict:
    if harness_outcome in _UNMEASURED_OUTCOMES:
        return LiveTrialVerdict.UNMEASURED
    if harness_outcome in _ERROR_OUTCOMES:
        if failure_domain == FailureDomain.AGENT.value:
            return LiveTrialVerdict.FAILED
        return LiveTrialVerdict.UNMEASURED

    if (
        eval_configs
        and call_execution.eval_outputs
        and call_execution.status == CallExecution.CallStatus.COMPLETED
    ):
        computed = call_outcome(
            cast(CallExecution, call_execution), eval_configs, eval_specs
        )
        if computed == _HarnessOutcomeStatus.PASSED.value:
            return LiveTrialVerdict.PASSED
        if computed == _HarnessOutcomeStatus.FAILED.value:
            return LiveTrialVerdict.FAILED
        return LiveTrialVerdict.UNMEASURED

    if receipt_status == _ReceiptStatus.PASSED.value:
        return LiveTrialVerdict.PASSED
    if receipt_status == _ReceiptStatus.FAILED.value:
        return LiveTrialVerdict.FAILED
    return LiveTrialVerdict.UNMEASURED


def _project_without_receipt(
    *,
    call_execution: _CallProjectionRow,
    trial_events: _TrialEventState | None,
    run_status: LiveRunStatus,
    is_terminal_run: bool,
    job: HostedHarnessJob | None,
    eval_configs: dict[str, SimulateEvalConfig],
    eval_specs: dict[str, EvalScoringSpec],
    fallback_turn_count: int = 0,
) -> tuple[
    LiveTrialState,
    LiveTrialVerdict | None,
    LiveTrialEndedReason | None,
    datetime | None,
    datetime | None,
    int,
]:
    event_started = trial_events is not None and trial_events.started
    event_grading = trial_events is not None and trial_events.grading
    event_turn_count = trial_events.turn_count if trial_events is not None else 0
    started_at = call_execution.started_at or (
        trial_events.started_at if trial_events is not None else None
    )
    has_started = (
        event_started
        or call_execution.started_at is not None
        or call_execution.status
        in {
            CallExecution.CallStatus.ONGOING,
            CallExecution.CallStatus.ANALYZING,
            CallExecution.CallStatus.COMPLETED,
        }
    )

    if job is None:
        return _project_classic_call(
            call_execution=call_execution,
            is_terminal_run=is_terminal_run,
            eval_configs=eval_configs,
            eval_specs=eval_specs,
            fallback_turn_count=fallback_turn_count,
        )

    if is_terminal_run:
        ended_reason = _terminal_missing_receipt_reason(
            job=job,
            run_status=run_status,
            call_execution=call_execution,
            started=has_started,
        )
        if has_started:
            ended_at = (
                call_execution.ended_at
                or call_execution.completed_at
                or job.terminal_at
            )
            return (
                LiveTrialState.INTERRUPTED,
                None,
                ended_reason,
                started_at,
                ended_at,
                event_turn_count,
            )
        return (
            LiveTrialState.NOT_STARTED,
            None,
            ended_reason,
            None,
            None,
            0,
        )

    if event_grading or call_execution.status == CallExecution.CallStatus.ANALYZING:
        return (
            LiveTrialState.GRADING,
            None,
            None,
            started_at,
            None,
            event_turn_count,
        )

    if event_started or call_execution.status == CallExecution.CallStatus.ONGOING:
        return (
            LiveTrialState.RUNNING,
            None,
            None,
            started_at,
            None,
            event_turn_count,
        )

    if call_execution.status == CallExecution.CallStatus.CANCELLED:
        cancel_code = job.cancel_reason or USER_CANCELED
        ended_reason = resolve_live_ended_reason(
            code=cancel_code,
            domain=FailureDomain.PLATFORM_SYNC.value,
        )
        if has_started:
            return (
                LiveTrialState.INTERRUPTED,
                None,
                ended_reason,
                started_at,
                call_execution.ended_at or call_execution.completed_at,
                event_turn_count,
            )
        return (
            LiveTrialState.NOT_STARTED,
            None,
            ended_reason,
            None,
            None,
            0,
        )

    return (
        LiveTrialState.QUEUED,
        None,
        None,
        None,
        None,
        0,
    )


def _project_classic_call(
    *,
    call_execution: _CallProjectionRow,
    is_terminal_run: bool,
    eval_configs: dict[str, SimulateEvalConfig],
    eval_specs: dict[str, EvalScoringSpec],
    fallback_turn_count: int = 0,
) -> tuple[
    LiveTrialState,
    LiveTrialVerdict | None,
    LiveTrialEndedReason | None,
    datetime | None,
    datetime | None,
    int,
]:
    resolved_turns = resolve_call_turn_count(
        getattr(call_execution, "conversation_metrics_data", None),
        None,
    )
    settled_turn_count = (
        resolved_turns if resolved_turns is not None else fallback_turn_count
    )
    call_status = call_execution.status
    if call_status == CallExecution.CallStatus.COMPLETED:
        computed = call_outcome(
            cast(CallExecution, call_execution), eval_configs, eval_specs
        )
        verdict = (
            LiveTrialVerdict.PASSED
            if computed == _HarnessOutcomeStatus.PASSED.value
            else LiveTrialVerdict.FAILED
            if computed == _HarnessOutcomeStatus.FAILED.value
            else LiveTrialVerdict.UNMEASURED
        )
        return (
            LiveTrialState.DONE,
            verdict,
            None,
            call_execution.started_at,
            call_execution.ended_at or call_execution.completed_at,
            settled_turn_count,
        )
    if call_status == CallExecution.CallStatus.CANCELLED:
        started = call_execution.started_at is not None
        return (
            LiveTrialState.INTERRUPTED if started else LiveTrialState.NOT_STARTED,
            None,
            resolve_live_ended_reason(
                code=LiveEndedReasonCode.USER_CANCELED.value,
                domain=FailureDomain.PLATFORM_SYNC.value,
            ),
            call_execution.started_at if started else None,
            (call_execution.ended_at or call_execution.completed_at)
            if started
            else None,
            settled_turn_count if started else 0,
        )
    if call_status == CallExecution.CallStatus.FAILED:
        return (
            LiveTrialState.DONE,
            LiveTrialVerdict.FAILED,
            resolve_live_ended_reason(
                code=call_execution.ended_reason
                or LiveEndedReasonCode.CALL_FAILED.value,
                domain=FailureDomain.AGENT.value,
            ),
            call_execution.started_at,
            call_execution.ended_at or call_execution.completed_at,
            settled_turn_count,
        )
    if call_status == CallExecution.CallStatus.ANALYZING:
        return (
            LiveTrialState.GRADING,
            None,
            None,
            call_execution.started_at,
            None,
            0,
        )
    if call_status == CallExecution.CallStatus.ONGOING:
        return (
            LiveTrialState.RUNNING,
            None,
            None,
            call_execution.started_at,
            None,
            0,
        )
    if is_terminal_run:
        return (
            LiveTrialState.NOT_STARTED,
            None,
            resolve_live_ended_reason(
                code=LiveEndedReasonCode.NOT_STARTED.value,
                domain=FailureDomain.PLATFORM_SYNC.value,
            ),
            None,
            None,
            0,
        )
    return (LiveTrialState.QUEUED, None, None, None, None, 0)


def _terminal_missing_receipt_reason(
    *,
    job: HostedHarnessJob,
    run_status: LiveRunStatus,
    call_execution: _CallProjectionRow,
    started: bool,
) -> LiveTrialEndedReason:
    if (
        _is_canceled_run(job, run_status)
        or call_execution.status == CallExecution.CallStatus.CANCELLED
    ):
        return resolve_live_ended_reason(
            code=job.cancel_reason or USER_CANCELED,
            domain=FailureDomain.PLATFORM_SYNC.value,
        )
    failure = job.failure if isinstance(job.failure, Mapping) else None
    if failure is not None:
        return resolve_live_ended_reason(
            code=str(failure.get("code") or ""),
            domain=str(failure.get("domain") or ""),
        )
    if started:
        return resolve_live_ended_reason(
            code=LiveEndedReasonCode.RESULT_NOT_RECEIVED.value,
            domain=FailureDomain.INFRASTRUCTURE.value,
        )
    return resolve_live_ended_reason(
        code=LiveEndedReasonCode.NOT_STARTED.value,
        domain=FailureDomain.PLATFORM_SYNC.value,
    )


def _is_canceled_run(
    job: HostedHarnessJob | None,
    run_status: LiveRunStatus,
) -> bool:
    if run_status in {
        LiveRunStatus.STOP_REQUESTED,
        LiveRunStatus.STOPPED,
        LiveRunStatus.STOP_UNCONFIRMED,
        LiveRunStatus.CLEANUP_FAILED,
    }:
        return True
    return job is not None and (
        job.cancel_requested_at is not None
        or job.state == HostedHarnessJob.State.CANCELED
    )


def _compute_counts_and_critical(
    trials: Sequence[LiveTrialRow],
) -> tuple[LiveRunCounts, LiveRunCriticalCounts]:
    counts: LiveRunCounts = {
        "total": len(trials),
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 0,
        "passed": 0,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 0,
        "not_started": 0,
    }
    critical: LiveRunCriticalCounts = {
        "total": 0,
        "passed": 0,
        "failed": 0,
    }
    for trial in trials:
        state = trial["state"]
        if state == LiveTrialState.QUEUED.value:
            counts["queued"] += 1
        elif state == LiveTrialState.RUNNING.value:
            counts["running"] += 1
        elif state == LiveTrialState.GRADING.value:
            counts["grading"] += 1
        elif state == LiveTrialState.DONE.value:
            counts["done"] += 1
        elif state == LiveTrialState.INTERRUPTED.value:
            counts["interrupted"] += 1
        else:
            counts["not_started"] += 1

        is_critical = trial["critical"]
        if is_critical:
            critical["total"] += 1

        if state == LiveTrialState.DONE.value:
            verdict = trial["verdict"]
            if verdict == LiveTrialVerdict.PASSED.value:
                counts["passed"] += 1
                if is_critical:
                    critical["passed"] += 1
            elif verdict == LiveTrialVerdict.FAILED.value:
                counts["failed"] += 1
                if is_critical:
                    critical["failed"] += 1
            else:
                counts["not_scored"] += 1

    return counts, critical


def _resolve_stage_type_for_run(
    *,
    execution: TestExecution,
    job: HostedHarnessJob | None,
) -> LiveStageType:
    payload: Mapping[str, Any] = (
        job.payload if job is not None and isinstance(job.payload, Mapping) else {}
    )
    raw_agent = payload.get("agent")
    agent_config: Mapping[str, Any] = (
        raw_agent if isinstance(raw_agent, Mapping) else {}
    )
    raw_source = payload.get("source")
    source_config: Mapping[str, Any] = (
        raw_source if isinstance(raw_source, Mapping) else {}
    )
    connector = _resolve_connector(
        raw_connector=str(agent_config.get("connector") or "").strip().lower(),
        raw_source_kind=str(source_config.get("kind") or "").strip().lower(),
        raw_source_provider=str(source_config.get("provider") or "").strip().lower(),
        execution=execution,
    )
    return _resolve_stage_type(connector=connector, execution=execution)


def _resolve_agent(
    *,
    execution: TestExecution,
    job: HostedHarnessJob | None,
    observed_multi_agent: bool,
) -> LiveRunAgent:
    payload: Mapping[str, Any] = (
        job.payload if job is not None and isinstance(job.payload, Mapping) else {}
    )
    raw_agent = payload.get("agent")
    agent_config: Mapping[str, Any] = (
        raw_agent if isinstance(raw_agent, Mapping) else {}
    )
    raw_source = payload.get("source")
    source_config: Mapping[str, Any] = (
        raw_source if isinstance(raw_source, Mapping) else {}
    )
    raw_metadata = payload.get("metadata")
    metadata: Mapping[str, Any] = (
        raw_metadata if isinstance(raw_metadata, Mapping) else {}
    )

    raw_connector = str(agent_config.get("connector") or "").strip().lower()
    raw_source_kind = str(source_config.get("kind") or "").strip().lower()
    raw_source_provider = str(source_config.get("provider") or "").strip().lower()

    connector = _resolve_connector(
        raw_connector=raw_connector,
        raw_source_kind=raw_source_kind,
        raw_source_provider=raw_source_provider,
        execution=execution,
    )
    type_stage = _resolve_stage_type(connector=connector, execution=execution)
    provider = _resolve_provider(
        connector=connector,
        raw_source_provider=raw_source_provider,
    )
    multi_agent = observed_multi_agent or _has_declared_workers(
        job=job,
        agent_config=agent_config,
        metadata=metadata,
    )
    return {
        "type_stage": type_stage.value,
        "connector": connector.value,
        "provider": provider,
        "multi_agent": multi_agent,
    }


def _resolve_connector(
    *,
    raw_connector: str,
    raw_source_kind: str,
    raw_source_provider: str,
    execution: TestExecution,
) -> LiveAgentConnector:
    if (
        raw_connector in _VALID_CONNECTORS
        and raw_connector != LiveAgentConnector.AUTO.value
    ):
        return LiveAgentConnector(raw_connector)
    if raw_source_kind in _SOURCE_KIND_CONNECTORS:
        return LiveAgentConnector(raw_source_kind)
    if raw_source_provider in _VALID_CONNECTORS:
        return LiveAgentConnector(raw_source_provider)
    if raw_connector == LiveAgentConnector.AUTO.value:
        return LiveAgentConnector.AUTO
    if (
        execution.agent_definition_id
        and execution.agent_definition is not None
        and execution.agent_definition.agent_type
        == AgentDefinition.AgentTypeChoices.VOICE
    ):
        return LiveAgentConnector.LIVEKIT
    return LiveAgentConnector.HOSTED_AGENT


def _resolve_stage_type(
    *,
    connector: LiveAgentConnector,
    execution: TestExecution,
) -> LiveStageType:
    if connector.value in _CALL_STAGE_CONNECTORS:
        return LiveStageType.CALL
    if connector.value in _TOOL_LOG_STAGE_CONNECTORS:
        return LiveStageType.TOOL_LOG
    if (
        connector == LiveAgentConnector.AUTO
        and execution.agent_definition_id
        and execution.agent_definition is not None
        and execution.agent_definition.agent_type
        == AgentDefinition.AgentTypeChoices.VOICE
    ):
        return LiveStageType.CALL
    return LiveStageType.CHAT


def _resolve_provider(
    *,
    connector: LiveAgentConnector,
    raw_source_provider: str,
) -> str | None:
    if connector == LiveAgentConnector.RETELL_CHAT:
        return LiveAgentConnector.RETELL.value
    if connector.value in _PROVIDER_CONNECTORS:
        return connector.value
    if raw_source_provider:
        return raw_source_provider[:_MAX_PROVIDER_LENGTH]
    return None


def _has_declared_workers(
    *,
    job: HostedHarnessJob | None,
    agent_config: Mapping[str, Any],
    metadata: Mapping[str, Any],
) -> bool:
    if job is not None and declared_workers(job):
        return True
    if metadata.get("multi_agent") is True:
        return True
    workers = agent_config.get("workers") or metadata.get("workers")
    return isinstance(workers, list) and len(workers) > 0


def _resolve_versions(
    execution: TestExecution,
    job: HostedHarnessJob | None,
) -> LiveRunVersions:
    agent_version = (
        (job.agent_version if job is not None and job.agent_version_id else None)
        or (execution.agent_version if execution.agent_version_id else None)
        or (
            execution.run_test.agent_version
            if execution.run_test.agent_version_id
            else None
        )
    )
    agent_label = _format_agent_version_label(agent_version)
    environment_label = _format_piece_version_label(
        job.environment_version
        if job is not None and job.environment_version_id
        else None
    )
    suite_label = _format_piece_version_label(
        job.suite_version if job is not None and job.suite_version_id else None
    )
    return {
        "agent_label": agent_label,
        "environment_label": environment_label,
        "suite_label": suite_label,
    }


def _format_agent_version_label(agent_version: Any) -> str | None:
    if agent_version is None:
        return None
    version_name = getattr(agent_version, "version_name", None)
    if isinstance(version_name, str) and version_name.strip():
        return version_name.strip()[:255]
    version_number = getattr(agent_version, "version_number", None)
    if version_number is not None:
        return f"v{version_number}"
    return None


def _format_piece_version_label(version: Any) -> str | None:
    if version is None:
        return None
    version_number = getattr(version, "version_number", None)
    if version_number is not None:
        return f"v{version_number}"
    return None


def _resolve_stops(
    job: HostedHarnessJob | None,
) -> tuple[RunStop | None, list[RunStop]]:
    if job is None:
        return None, []
    return stop_summary(job), stop_history(job)


def _resolve_resume(
    execution: TestExecution,
    job: HostedHarnessJob | None,
    trial_sources: Sequence[_TrialSource],
    all_receipts: Sequence[HostedHarnessReceipt],
    *,
    trials: Sequence[LiveTrialRow] = (),
) -> LiveRunResume:
    history = list((execution.execution_metadata or {}).get(RESUMES) or [])
    retried_count = compute_retried_count(
        history=history,
        job=job,
        trial_attempt_numbers=[trial["attempt_number"] for trial in trials],
    )
    if (
        execution.status not in SETTLED_RUN_STATUSES
        or job is None
        or job.environment_id is None
        or job.fix_run_id is not None
        or job.state not in INTERRUPTED_JOB_STATES
    ):
        return {
            "resumable": False,
            "finished": None,
            "unfinished": None,
            "history": history,
            "retried_count": retried_count,
        }

    billable_execution_ids = {
        receipt.execution_id
        for receipt in all_receipts
        if receipt.execution_id is not None and _receipt_is_billable(receipt)
    }
    total_executions = sum(
        1 for source in trial_sources if source.execution_id is not None
    )
    finished_count = sum(
        1
        for source in trial_sources
        if source.execution_id is not None
        and source.execution_id in billable_execution_ids
    )
    unfinished_count = total_executions - finished_count
    if unfinished_count <= 0:
        return {
            "resumable": False,
            "finished": None,
            "unfinished": None,
            "history": history,
            "retried_count": retried_count,
        }
    return {
        "resumable": True,
        "finished": finished_count,
        "unfinished": unfinished_count,
        "history": history,
        "retried_count": retried_count,
    }


def _receipt_is_billable(receipt: HostedHarnessReceipt) -> bool:
    body = receipt.body if isinstance(receipt.body, Mapping) else {}
    failure = body.get("failure") if isinstance(body.get("failure"), Mapping) else None
    failure_domain = failure.get("domain") if failure is not None else None
    return is_billable_receipt(receipt.status, body.get("call"), failure_domain)


def _resolve_pause(
    run_status: LiveRunStatus,
    event_projection: _EventProjection,
    server_now: datetime,
) -> LiveRunPause | None:
    return resolve_live_pause(
        run_status=run_status,
        active_pauses=event_projection.active_pauses,
        server_now=server_now,
    )


def _resolve_epoch(job: HostedHarnessJob | None) -> LiveRunEpoch | None:
    return resolve_live_epoch(job)


def _resolve_group(job: HostedHarnessJob | None) -> LiveRunGroupRef | None:
    if job is None or job.run_group_id is None:
        return None
    if "run_group" in job._state.fields_cache:
        group: SimulationRunGroup | None = job._state.fields_cache["run_group"]
    else:
        group = SimulationRunGroup.no_workspace_objects.filter(
            id=job.run_group_id
        ).first()
    if group is None or group.deleted or group.organization_id != job.organization_id:
        return None
    member_count = group.member_count
    position = job.run_group_position
    if (
        isinstance(member_count, bool)
        or not isinstance(member_count, int)
        or member_count < 1
        or isinstance(position, bool)
        or not isinstance(position, int)
        or position < 1
        or position > member_count
    ):
        return None
    return {
        "id": str(group.id),
        "member_count": member_count,
        "position": position,
    }


_CALL_MONITOR_PROVIDERS: frozenset[str] = frozenset(CallMonitorProvider.values)
_LISTEN_SUPPORTED_VOICE_CONNECTORS: frozenset[str] = frozenset(
    {
        LiveAgentConnector.VAPI.value,
        LiveAgentConnector.LIVEKIT.value,
    }
)


def _resolve_listen_live(
    *,
    agent: LiveRunAgent,
    run_status: LiveRunStatus,
    trials: Sequence[LiveTrialRow],
    events_by_key: Mapping[str, _TrialEventState],
    server_now: datetime,
) -> tuple[LiveRunListenCapability, datetime | None]:
    is_voice_listen_supported = agent["connector"] in _LISTEN_SUPPORTED_VOICE_CONNECTORS
    if not is_voice_listen_supported:
        return (
            {
                "available": False,
                "reason": LiveListenUnavailableReason.PROVIDER_UNSUPPORTED.value,
            },
            None,
        )

    if run_status in TERMINAL_LIVE_RUN_STATUSES:
        return (
            {
                "available": False,
                "reason": LiveListenUnavailableReason.CALL_ENDED.value,
            },
            None,
        )

    active_running_keys = [
        trial["scenario_key"]
        for trial in trials
        if trial["state"] == LiveTrialState.RUNNING.value
    ]
    if not active_running_keys:
        has_ended_trials = any(
            trial["state"]
            in {
                LiveTrialState.GRADING.value,
                LiveTrialState.DONE.value,
                LiveTrialState.INTERRUPTED.value,
            }
            for trial in trials
        )
        return (
            {
                "available": False,
                "reason": (
                    LiveListenUnavailableReason.CALL_ENDED.value
                    if has_ended_trials
                    and all(
                        trial["state"] != LiveTrialState.QUEUED.value
                        for trial in trials
                    )
                    else LiveListenUnavailableReason.NOT_CONNECTED.value
                ),
            },
            None,
        )

    saw_unbounded_monitor = False
    valid_monitor_expiries: list[datetime] = []
    saw_expired_monitor = False
    saw_connected_call = False
    for scenario_key in active_running_keys:
        trial_events = events_by_key.get(scenario_key)
        if trial_events is None:
            continue
        if trial_events.has_monitor:
            if trial_events.monitor_expires_at is None:
                saw_unbounded_monitor = True
            elif trial_events.monitor_expires_at > server_now:
                valid_monitor_expiries.append(trial_events.monitor_expires_at)
            else:
                saw_expired_monitor = True
        if trial_events.connected:
            saw_connected_call = True

    if saw_unbounded_monitor:
        return ({"available": True, "reason": None}, None)
    if valid_monitor_expiries:
        return ({"available": True, "reason": None}, max(valid_monitor_expiries))
    if saw_expired_monitor:
        return (
            {
                "available": False,
                "reason": LiveListenUnavailableReason.EXPIRED.value,
            },
            None,
        )
    if saw_connected_call:
        return (
            {
                "available": False,
                "reason": LiveListenUnavailableReason.UNAVAILABLE.value,
            },
            None,
        )
    return (
        {
            "available": False,
            "reason": LiveListenUnavailableReason.NOT_CONNECTED.value,
        },
        None,
    )


def _resolve_run_started_at(
    execution: TestExecution,
    job: HostedHarnessJob | None,
    run_status: LiveRunStatus,
    trials: Sequence[LiveTrialRow],
) -> datetime | None:
    if run_status == LiveRunStatus.QUEUED and not any(
        trial["started_at"] is not None for trial in trials
    ):
        return None
    return execution.started_at


def _resolve_run_ended_at(
    execution: TestExecution,
    job: HostedHarnessJob | None,
    run_status: LiveRunStatus,
) -> datetime | None:
    if run_status not in TERMINAL_LIVE_RUN_STATUSES:
        return None
    if job is not None:
        return job.terminal_at or execution.completed_at or job.updated_at
    return execution.completed_at or execution.updated_at


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        parsed = parse_datetime(value.strip())
        if parsed is not None:
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _format_timestamp(value: datetime) -> str:
    aware = (
        value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    )
    return aware.isoformat().replace("+00:00", "Z")


def _format_optional_timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _format_timestamp(value)


__all__ = [
    "LIVE_RUN_SNAPSHOT_ACTIVE_TTL_SECONDS",
    "LIVE_RUN_SNAPSHOT_CACHE_VERSION",
    "LIVE_RUN_SNAPSHOT_EPOCH_TTL_SECONDS",
    "LIVE_RUN_SNAPSHOT_TERMINAL_TTL_SECONDS",
    "LiveRunAgent",
    "LiveRunCounts",
    "LiveRunCriticalCounts",
    "LiveRunEpoch",
    "LiveRunGroupRef",
    "LiveRunListenCapability",
    "LiveRunPause",
    "LiveRunResume",
    "LiveRunSnapshot",
    "LiveRunSummary",
    "LiveRunVersions",
    "LiveTrialRow",
    "build_live_run_snapshot",
    "derive_live_run_status",
    "get_live_run_snapshot",
    "invalidate_live_run_snapshot",
    "live_run_snapshot_cache_key",
    "live_run_snapshot_epoch_cache_key",
    "scoped_live_execution",
]
