from __future__ import annotations

import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any, TypedDict

import requests
import structlog
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessJob,
    HostedHarnessReceipt,
    RunStopRecord,
)
from simulate.serializers.harness_job import CONNECTOR_ALIASES, LIVEKIT_ALIASES
from simulate.temporal.constants import HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES

logger = structlog.get_logger(__name__)

Confirmation = HostedHarnessJob.CancelConfirmation
StopStatus = RunStopRecord.Status
StopKind = RunStopRecord.Kind
UncheckedReason = RunStopRecord.UncheckedReason

CLEANUP_GRACE = timedelta(minutes=10)
CLEANUP_RETRY_WINDOW = timedelta(minutes=HOSTED_HARNESS_CLEANUP_RETRY_WINDOW_MINUTES)
PROVIDER_CHECK_WINDOW = timedelta(minutes=5)
_CHECK_MEMORY_TTL = PROVIDER_CHECK_WINDOW + timedelta(minutes=5)

_CONFIRMED = frozenset({Confirmation.SANDBOX_ABSENT, Confirmation.PROVIDER_CALL_ENDED})
_UNCHECKED: dict[str, str] = {
    UncheckedReason.NO_KEY: Confirmation.UNCHECKED_NO_KEY,
    UncheckedReason.KEY_REJECTED: Confirmation.UNCHECKED_KEY_REJECTED,
    UncheckedReason.NO_TARGET: Confirmation.UNCHECKED_NO_TARGET,
    UncheckedReason.NO_CALLS: Confirmation.UNCHECKED_NO_CALLS,
    UncheckedReason.TOO_MANY_CALLS: Confirmation.UNCHECKED_TOO_MANY_CALLS,
}
_UNCONFIRMED = frozenset(
    {Confirmation.PROVIDER_CALL_OPEN, Confirmation.PROVIDER_UNCHECKED}
    | set(_UNCHECKED.values())
)
_TERMINAL = frozenset(
    {
        HostedHarnessJob.State.CANCELED,
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
    }
)
_SANDBOX_SOURCES = frozenset({"github", "archive"})
_TARGET_FIELDS = {"vapi": "assistant_id", "retell": "agent_id"}
_LIVEKIT = "livekit"
_SANDBOX_LIKE_CONNECTORS = frozenset({_LIVEKIT})
_PROVIDER_CONNECTORS = frozenset({*_TARGET_FIELDS, *_SANDBOX_LIKE_CONNECTORS})
_PROVIDER_NAMES = {
    "vapi": "Vapi",
    "retell": "Retell",
    "livekit": "LiveKit",
    "phone": "the phone line",
}
_VAPI_CALLS_URL = "https://api.vapi.ai/call"
_RETELL_CALL_URL = "https://api.retellai.com/v2/get-call"
_VAPI_WEB_CALL = "vapi.websocketCall"
_VAPI_ENDED = frozenset({"ended"})
_VAPI_PAGE_LIMIT = 100
_VAPI_DEFAULT_MAX_LIST_PAGES = 10
_VAPI_MAX_LIST_PAGES = 50
_RETELL_CALLS_URL = "https://api.retellai.com/v3/list-calls"
_RETELL_ENDED = frozenset({"ended", "not_connected", "error"})
_RETELL_PAGE_LIMIT = 1000
_REQUEST_TIMEOUT_SECONDS = 10
_CALL_READ_BUDGET_SECONDS = 40
_CALL_READ_BUDGET_PER_EXTRA_CALL_SECONDS = 0.25
_MAX_CALL_READ_BUDGET_SECONDS = 120
_RATE_LIMIT_MAX_RETRIES = 2
_RATE_LIMIT_DEFAULT_BACKOFF_SECONDS = 1.0
_RATE_LIMIT_INLINE_WAIT_CAP_SECONDS = 5.0
_MAX_RETRY_AFTER_SECONDS = 60.0
_CALL_EVENTS = ("scenario_started", "call_connected")


class ProviderCalls(StrEnum):
    ENDED = "ended"
    ACTIVE = "active"
    UNKNOWN = "unknown"
    NO_KEY = "no_key"
    KEY_REJECTED = "key_rejected"
    NO_TARGET = "no_target"
    NO_CALLS = "no_calls"
    TOO_MANY_CALLS = "too_many_calls"
    UNREACHABLE = "unreachable"
    RATE_LIMITED = "rate_limited"
    CALL_NOT_FOUND = "call_not_found"


def unchecked_confirmation(outcome: ProviderCalls) -> str:
    return _UNCHECKED.get(str(outcome), Confirmation.PROVIDER_UNCHECKED)


class ProviderCallsActive(RuntimeError):
    pass


class ProviderRateLimited(RuntimeError):
    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("provider_rate_limited")
        self.retry_after = retry_after


class RunStop(TypedDict):
    status: str | None
    kind: str
    provider: str | None
    requested_at: str
    confirmed_at: str | None
    confirmed_by: str | None
    reason: str | None
    check_window_minutes: int
    cleanup_grace_minutes: int


def treated_as_sandbox(connector: Any) -> bool:
    return str(connector or "").strip().lower() in _SANDBOX_LIKE_CONNECTORS


def is_unchecked(by: str | None) -> bool:
    return by == Confirmation.PROVIDER_UNCHECKED or by in _UNCHECKED.values()


def stop_pending(job: HostedHarnessJob) -> bool:
    return (
        job.cancel_requested_at is not None
        and job.state in _TERMINAL
        and job.cancel_confirmed_by not in _CONFIRMED
    )


def _rank(by: str | None) -> int:
    if by in _CONFIRMED:
        return 3
    if by == Confirmation.CLEANUP_FAILED:
        return 2
    if by in _UNCONFIRMED:
        return 1
    return 0


def _status_for_confirmation(by: str | None) -> str:
    return {
        3: StopStatus.CONFIRMED,
        2: StopStatus.CLEANUP_FAILED,
        1: StopStatus.UNCONFIRMED,
    }.get(_rank(by), StopStatus.REQUESTED)


def cancel_status(job: HostedHarnessJob) -> str | None:
    if job.cancel_requested_at is None:
        return None
    return _status_for_confirmation(job.cancel_confirmed_by)


def stop_kind(payload: Mapping[str, Any]) -> str:
    from simulate.services.phone_telephony import uses_platform_phone_telephony

    connector = provider_connector(payload)
    if treated_as_sandbox(connector):
        return StopKind.SANDBOX
    if connector or uses_platform_phone_telephony(payload):
        return StopKind.PROVIDER
    source_kind = str((payload.get("source") or {}).get("kind") or "")
    if source_kind in _SANDBOX_SOURCES:
        return StopKind.SANDBOX
    return StopKind.ENDPOINT


def provider_name(connector: Any) -> str | None:
    return _PROVIDER_NAMES.get(str(connector or "").strip().lower())


def _stop_provider(payload: Mapping[str, Any], kind: str) -> str | None:
    connector = provider_connector(payload)
    agent = payload.get("agent")
    named = agent.get("connector") if isinstance(agent, Mapping) else None
    if kind == StopKind.PROVIDER or treated_as_sandbox(connector):
        return provider_name(named)
    return None


def _normalize_confirmation(by: str | None) -> tuple[str | None, str | None]:
    if not by:
        return None, None
    reason = next((key for key, value in _UNCHECKED.items() if value == by), None)
    return (Confirmation.PROVIDER_UNCHECKED if reason else by), reason


def serialize_stop_record(record: RunStopRecord) -> RunStop:
    return RunStop(
        status=record.status,
        kind=record.kind,
        provider=record.provider or None,
        requested_at=record.requested_at.isoformat(),
        confirmed_at=(record.confirmed_at.isoformat() if record.confirmed_at else None),
        confirmed_by=record.confirmed_by or None,
        reason=record.reason or None,
        check_window_minutes=record.check_window_minutes,
        cleanup_grace_minutes=record.cleanup_grace_minutes,
    )


def stop_summary(job: HostedHarnessJob) -> RunStop | None:
    if job.cancel_requested_at is None:
        return None
    payload = job.payload or {}
    kind = stop_kind(payload)
    confirmed_by, reason = _normalize_confirmation(job.cancel_confirmed_by or None)
    return RunStop(
        status=cancel_status(job),
        kind=kind,
        provider=_stop_provider(payload, kind),
        requested_at=job.cancel_requested_at.isoformat(),
        confirmed_at=job.cancel_confirmed_at.isoformat()
        if job.cancel_confirmed_at
        else None,
        confirmed_by=confirmed_by,
        reason=reason,
        check_window_minutes=_minutes(PROVIDER_CHECK_WINDOW),
        cleanup_grace_minutes=_minutes(CLEANUP_GRACE),
    )


def _minutes(window: timedelta) -> int:
    return int(window.total_seconds() // 60)


def stop_summaries(test_execution_ids: Iterable[Any]) -> dict[str, RunStop]:
    jobs = HostedHarnessJob.no_workspace_objects.filter(
        test_execution_id__in=list(test_execution_ids),
        cancel_requested_at__isnull=False,
    ).only(
        "test_execution_id",
        "payload",
        "cancel_requested_at",
        "cancel_confirmed_at",
        "cancel_confirmed_by",
    )
    stops: dict[str, RunStop] = {}
    for job in jobs:
        stop = stop_summary(job)
        if stop is not None:
            stops[str(job.test_execution_id)] = stop
    return stops


def stop_history(job: HostedHarnessJob) -> list[RunStop]:
    """Return recorded stops for a job ordered newest first, surviving resume and reruns."""
    prefetched = getattr(job, "_prefetched_objects_cache", None) or {}
    if "stop_records" in prefetched:
        records = sorted(
            prefetched["stop_records"],
            key=lambda record: (
                record.requested_at,
                record.stop_number,
                record.created_at,
            ),
            reverse=True,
        )
    else:
        records = list(
            RunStopRecord.no_workspace_objects.filter(job=job).order_by(
                "-requested_at", "-stop_number", "-created_at"
            )
        )
    if records:
        return [serialize_stop_record(record) for record in records]
    legacy = stop_summary(job)
    return [legacy] if legacy is not None else []


def stop_histories(test_execution_ids: Iterable[Any]) -> dict[str, list[RunStop]]:
    """Batch-fetch newest-first stop histories keyed by test_execution_id."""
    execution_ids = list(test_execution_ids)
    if not execution_ids:
        return {}
    by_execution: dict[str, list[RunStop]] = defaultdict(list)
    records = (
        RunStopRecord.no_workspace_objects.filter(
            job__test_execution_id__in=execution_ids
        )
        .select_related("job")
        .order_by("-requested_at", "-stop_number", "-created_at")
    )
    for record in records:
        if record.job.test_execution_id is not None:
            by_execution[str(record.job.test_execution_id)].append(
                serialize_stop_record(record)
            )
    missing_ids = [
        execution_id
        for execution_id in execution_ids
        if str(execution_id) not in by_execution
    ]
    if missing_ids:
        for execution_id, summary in stop_summaries(missing_ids).items():
            by_execution[execution_id] = [summary]
    return dict(by_execution)


def record_stop_request(
    job: HostedHarnessJob,
    *,
    requested_at: datetime,
    cancel_reason: str | None,
) -> RunStopRecord:
    last_number = (
        RunStopRecord.no_workspace_objects.filter(job=job)
        .order_by("-stop_number")
        .values_list("stop_number", flat=True)
        .first()
        or 0
    )
    payload = job.payload or {}
    kind = stop_kind(payload)
    record: RunStopRecord = RunStopRecord.no_workspace_objects.create(
        job=job,
        stop_number=last_number + 1,
        attempt_number=job.current_attempt_number,
        status=StopStatus.REQUESTED,
        kind=kind,
        provider=_stop_provider(payload, kind),
        requested_at=requested_at,
        cancel_reason=cancel_reason,
        check_window_minutes=_minutes(PROVIDER_CHECK_WINDOW),
        cleanup_grace_minutes=_minutes(CLEANUP_GRACE),
    )
    return record


def ensure_active_stop_record(job: HostedHarnessJob) -> RunStopRecord | None:
    if job.cancel_requested_at is None:
        return None
    confirmed_by, reason = _normalize_confirmation(job.cancel_confirmed_by or None)
    status = _status_for_confirmation(job.cancel_confirmed_by)
    existing: RunStopRecord | None = (
        RunStopRecord.no_workspace_objects.select_for_update()
        .filter(job=job)
        .order_by("-stop_number")
        .first()
    )
    if existing is not None:
        same_stop = existing.requested_at == job.cancel_requested_at or (
            existing.confirmed_at is None
            and job.state == HostedHarnessJob.State.CLEANING_UP
        )
        if same_stop:
            if _rank(job.cancel_confirmed_by) > _rank(existing.confirmed_by):
                existing.status = status
                existing.confirmed_at = job.cancel_confirmed_at
                existing.confirmed_by = confirmed_by or ""
                existing.reason = reason
                existing.save(
                    update_fields=[
                        "status",
                        "confirmed_at",
                        "confirmed_by",
                        "reason",
                        "updated_at",
                    ]
                )
            return existing
    last_number = existing.stop_number if existing is not None else 0
    payload = job.payload or {}
    kind = stop_kind(payload)
    record: RunStopRecord = RunStopRecord.no_workspace_objects.create(
        job=job,
        stop_number=last_number + 1,
        attempt_number=job.current_attempt_number,
        status=status,
        kind=kind,
        provider=_stop_provider(payload, kind),
        requested_at=job.cancel_requested_at,
        confirmed_at=job.cancel_confirmed_at,
        confirmed_by=confirmed_by or "",
        reason=reason,
        cancel_reason=job.cancel_reason,
        check_window_minutes=_minutes(PROVIDER_CHECK_WINDOW),
        cleanup_grace_minutes=_minutes(CLEANUP_GRACE),
    )
    return record


def _sync_active_stop_record(
    job: HostedHarnessJob, *, by: str, confirmed_at: datetime
) -> None:
    confirmed_by, reason = _normalize_confirmation(by)
    status = _status_for_confirmation(by)
    record = (
        RunStopRecord.no_workspace_objects.select_for_update()
        .filter(job=job)
        .order_by("-stop_number")
        .first()
    )
    if record is None:
        if job.cancel_requested_at is None:
            return
        payload = job.payload or {}
        kind = stop_kind(payload)
        RunStopRecord.no_workspace_objects.create(
            job=job,
            stop_number=1,
            attempt_number=job.current_attempt_number,
            status=status,
            kind=kind,
            provider=_stop_provider(payload, kind),
            requested_at=job.cancel_requested_at,
            confirmed_at=confirmed_at,
            confirmed_by=confirmed_by or "",
            reason=reason,
            cancel_reason=job.cancel_reason,
            check_window_minutes=_minutes(PROVIDER_CHECK_WINDOW),
            cleanup_grace_minutes=_minutes(CLEANUP_GRACE),
        )
        return
    if _rank(by) <= _rank(record.confirmed_by):
        return
    record.status = status
    record.confirmed_at = confirmed_at
    record.confirmed_by = confirmed_by or ""
    record.reason = reason
    record.save(
        update_fields=[
            "status",
            "confirmed_at",
            "confirmed_by",
            "reason",
            "updated_at",
        ]
    )


def provider_connector(payload: Mapping[str, Any]) -> str | None:
    from simulate.services.phone_telephony import uses_platform_phone_telephony

    agent = payload.get("agent")
    if not isinstance(agent, Mapping):
        return None
    connector = str(agent.get("connector") or "").strip().lower()
    if connector not in _PROVIDER_CONNECTORS or uses_platform_phone_telephony(payload):
        return None
    return connector


def confirm_cancel(job: HostedHarnessJob) -> None:
    from simulate.services.phone_telephony import uses_platform_phone_telephony

    if not stop_pending(job):
        return
    payload = job.payload or {}
    if uses_platform_phone_telephony(payload):
        record_confirmation(job.id, Confirmation.PROVIDER_CALL_ENDED)
    elif provider_connector(payload) is not None:
        from simulate.tasks.hosted_harness_cancel import schedule_provider_call_check

        job_id = str(job.id)
        transaction.on_commit(lambda: schedule_provider_call_check(job_id))
    elif str((payload.get("source") or {}).get("kind") or "") in _SANDBOX_SOURCES:
        record_confirmation(job.id, Confirmation.SANDBOX_ABSENT)


def record_confirmation(job_id: Any, by: str) -> bool:
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job_id
        )
        if locked.cancel_requested_at is None:
            return False
        if _rank(by) <= _rank(locked.cancel_confirmed_by):
            return False
        now = timezone.now()
        locked.cancel_confirmed_at = now
        locked.cancel_confirmed_by = by
        locked.save(
            update_fields=["cancel_confirmed_at", "cancel_confirmed_by", "updated_at"]
        )
        _sync_active_stop_record(locked, by=by, confirmed_at=now)
        from simulate.selectors.live_run import invalidate_live_run_snapshot

        invalidate_live_run_snapshot(locked.test_execution_id)
    logger.info("hosted_harness_cancel_confirmed", job_id=str(job_id), by=by)
    return True


def _record_overdue_cleanup_failure_for(job: HostedHarnessJob | None) -> bool:
    if (
        job is None
        or job.cancel_requested_at is None
        or timezone.now() - job.cancel_requested_at < CLEANUP_GRACE
    ):
        return False
    return record_confirmation(job.id, Confirmation.CLEANUP_FAILED)


def record_overdue_cleanup_failure(attempt_id: Any) -> bool:
    job = (
        HostedHarnessJob.no_workspace_objects.filter(attempts__id=attempt_id)
        .only("id", "cancel_requested_at")
        .first()
    )
    return _record_overdue_cleanup_failure_for(job)


def record_overdue_cleanup_failure_for_job(job_id: Any) -> bool:
    job = (
        HostedHarnessJob.no_workspace_objects.filter(id=job_id)
        .only("id", "cancel_requested_at")
        .first()
    )
    return _record_overdue_cleanup_failure_for(job)


def _cleanup_retry_exhausted_for(
    job: HostedHarnessJob | None, *, attempt_id: Any = None
) -> bool:
    if job is None or job.cancel_requested_at is None:
        return False
    elapsed = timezone.now() - job.cancel_requested_at
    if elapsed < CLEANUP_RETRY_WINDOW:
        return False
    record_confirmation(job.id, Confirmation.CLEANUP_FAILED)
    from simulate.services.hosted_harness import settle_cleanup_exhausted_job

    settle_cleanup_exhausted_job(job.id, attempt_id=attempt_id)
    logger.warning(
        "hosted_harness_cleanup_retry_exhausted",
        alert=True,
        job_id=str(job.id),
        attempt_id=str(attempt_id) if attempt_id else None,
        elapsed_seconds=int(elapsed.total_seconds()),
        cleanup_retry_window_minutes=_minutes(CLEANUP_RETRY_WINDOW),
    )
    return True


def cleanup_retry_exhausted(attempt_id: Any) -> bool:
    job = (
        HostedHarnessJob.no_workspace_objects.filter(attempts__id=attempt_id)
        .only("id", "cancel_requested_at")
        .first()
    )
    return _cleanup_retry_exhausted_for(job, attempt_id=attempt_id)


def cleanup_retry_exhausted_for_job(job_id: Any) -> bool:
    job = (
        HostedHarnessJob.no_workspace_objects.filter(id=job_id)
        .only("id", "cancel_requested_at")
        .first()
    )
    return _cleanup_retry_exhausted_for(job)


def _check_memory_key(job: HostedHarnessJob) -> str:
    requested = job.cancel_requested_at.isoformat() if job.cancel_requested_at else ""
    return f"hosted-harness-cancel-check:{job.id}:{requested}"


def check_memory(job: HostedHarnessJob) -> dict[str, Any]:
    stored = cache.get(_check_memory_key(job))
    return stored if isinstance(stored, dict) else {}


def remember_check(job: HostedHarnessJob, **values: Any) -> None:
    cache.set(
        _check_memory_key(job),
        {**check_memory(job), **values},
        timeout=int(_CHECK_MEMORY_TTL.total_seconds()),
    )


def forget_check(job: HostedHarnessJob) -> None:
    cache.delete(_check_memory_key(job))


def provider_calls(job: HostedHarnessJob) -> ProviderCalls:
    payload = job.payload or {}
    connector = provider_connector(payload)
    if connector is None:
        return ProviderCalls.UNKNOWN
    config = payload["agent"].get("config") or {}
    if treated_as_sandbox(connector):
        return _livekit_rooms(job, config)
    target = str(config.get(_TARGET_FIELDS[connector]) or "").strip()
    attempt = HostedHarnessAttempt.no_workspace_objects.filter(
        job=job, attempt_number=job.current_attempt_number
    ).first()
    if not target:
        return ProviderCalls.NO_TARGET
    if attempt is None:
        return ProviderCalls.UNKNOWN
    api_key = _job_secrets(job).get(CONNECTOR_ALIASES[connector][0])
    if not api_key:
        return ProviderCalls.NO_KEY
    call_ids = run_call_ids(job)
    ended = set(check_memory(job).get("ended") or ())
    try:
        if call_ids is not None:
            return _known_calls(
                connector, api_key, target, attempt.created_at, call_ids, ended
            )
        reader = _vapi_calls if connector == "vapi" else _retell_calls
        return reader(api_key, target, attempt.created_at)
    except ProviderRateLimited as error:
        _log_rate_limited(job, connector, error.retry_after)
        if error.retry_after is not None:
            remember_check(job, retry_after=error.retry_after)
        return ProviderCalls.RATE_LIMITED
    except requests.HTTPError as error:
        if _key_rejected(error):
            return ProviderCalls.KEY_REJECTED
        if _rate_limited(error):
            retry_after = _parse_retry_after(error.response)
            _log_rate_limited(job, connector, retry_after)
            if retry_after is not None:
                remember_check(job, retry_after=retry_after)
            return ProviderCalls.RATE_LIMITED
        _log_unreachable(job, connector, error)
        return ProviderCalls.UNREACHABLE
    except (requests.RequestException, ValueError) as error:
        _log_unreachable(job, connector, error)
        return ProviderCalls.UNREACHABLE
    finally:
        if ended:
            remember_check(job, ended=sorted(ended))


def _log_unreachable(job: HostedHarnessJob, connector: str, error: Exception) -> None:
    logger.warning(
        "hosted_harness_cancel_provider_unreachable",
        job_id=str(job.id),
        connector=connector,
        error=type(error).__name__,
    )


def _log_rate_limited(
    job: HostedHarnessJob, connector: str, retry_after: float | None
) -> None:
    logger.warning(
        "hosted_harness_cancel_provider_rate_limited",
        job_id=str(job.id),
        connector=connector,
        retry_after=retry_after,
    )


def run_call_ids(job: HostedHarnessJob) -> list[str] | None:
    attempt = HostedHarnessAttempt.no_workspace_objects.filter(
        job=job, attempt_number=job.current_attempt_number
    ).first()
    if attempt is None or not _events_complete(attempt):
        return None
    starts: Counter[str] = Counter()
    connected: dict[str, set[str]] = defaultdict(set)
    for event_type, payload in HostedHarnessEvent.no_workspace_objects.filter(
        attempt=attempt,
        accepted=True,
        event_type__in=_CALL_EVENTS,
    ).values_list("event_type", "payload"):
        body = payload or {}
        key = str(body.get("scenario_key") or "")
        if event_type == "scenario_started":
            starts[key] += 1
        elif body.get("provider_call_id"):
            connected[key].add(str(body["provider_call_id"]))
    received = _received_call_ids(job)
    ids: set[str] = set()
    for key in starts.keys() | connected.keys() | received.keys():
        known = connected[key] | ({received[key]} if received.get(key) else set())
        if len(known) < starts[key]:
            return None
        ids |= known
    return sorted(ids) if ids else None


def _events_complete(attempt: HostedHarnessAttempt) -> bool:
    if not attempt.terminal_event_received or attempt.released_event_gaps:
        return False
    events = HostedHarnessEvent.no_workspace_objects.filter(attempt=attempt)
    if events.filter(accepted=False, event_type__in=_CALL_EVENTS).exists():
        return False
    return not events.filter(sequence__gt=attempt.event_watermark).exists()


def _received_call_ids(job: HostedHarnessJob) -> dict[str, str]:
    received: dict[str, str] = {}
    for (
        execution_key,
        execution_call,
        scenario_key,
        scenario_call,
    ) in HostedHarnessReceipt.no_workspace_objects.filter(
        job=job, attempt_number=job.current_attempt_number
    ).values_list(
        "execution__execution_key",
        "execution__call_execution__customer_call_id",
        "scenario__scenario_key",
        "scenario__call_execution__customer_call_id",
    ):
        if execution_key:
            received[execution_key] = execution_call or ""
        else:
            received[scenario_key] = scenario_call or ""
    return received


def _key_rejected(error: requests.HTTPError) -> bool:
    return error.response is not None and error.response.status_code in (401, 403)


def _rate_limited(error: requests.HTTPError) -> bool:
    return error.response is not None and error.response.status_code == 429


def _parse_retry_after(response: Any) -> float | None:
    headers = getattr(response, "headers", None)
    if not isinstance(headers, Mapping):
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        raw = headers.get("retry-after")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        now = datetime.now(UTC)
        seconds = (retry_at - now).total_seconds()
    return max(0.0, min(seconds, _MAX_RETRY_AFTER_SECONDS))


def _call_read_budget_seconds(remaining_count: int) -> float:
    if _CALL_READ_BUDGET_SECONDS <= 0:
        return float(_CALL_READ_BUDGET_SECONDS)
    extra = (
        max(0, remaining_count - _VAPI_PAGE_LIMIT)
        * _CALL_READ_BUDGET_PER_EXTRA_CALL_SECONDS
    )
    return min(
        float(_MAX_CALL_READ_BUDGET_SECONDS),
        float(_CALL_READ_BUDGET_SECONDS) + extra,
    )


def _vapi_list_page_limit(remaining_count: int) -> int:
    needed = (remaining_count + _VAPI_PAGE_LIMIT - 1) // _VAPI_PAGE_LIMIT + 2
    return min(_VAPI_MAX_LIST_PAGES, max(_VAPI_DEFAULT_MAX_LIST_PAGES, needed))


def _vapi_get(
    url: str,
    *,
    headers: Mapping[str, str],
    timeout: float,
    params: Mapping[str, str] | None = None,
    deadline: float | None = None,
) -> Any:
    current_timeout = timeout
    for attempt in range(_RATE_LIMIT_MAX_RETRIES + 1):
        if params is not None:
            response = requests.get(
                url, headers=headers, params=params, timeout=current_timeout
            )
        else:
            response = requests.get(url, headers=headers, timeout=current_timeout)
        if getattr(response, "status_code", None) == 429:
            retry_after = _parse_retry_after(response)
            wait = (
                retry_after
                if retry_after is not None
                else min(
                    _RATE_LIMIT_DEFAULT_BACKOFF_SECONDS * (2**attempt),
                    _RATE_LIMIT_INLINE_WAIT_CAP_SECONDS,
                )
            )
            can_retry = (
                attempt < _RATE_LIMIT_MAX_RETRIES
                and wait <= _RATE_LIMIT_INLINE_WAIT_CAP_SECONDS
            )
            if can_retry and deadline is not None:
                left = deadline - time.monotonic()
                can_retry = left > wait + 1.0
            if can_retry:
                if wait > 0:
                    time.sleep(wait)
                if deadline is not None:
                    current_timeout = min(
                        max(deadline - time.monotonic(), 0.1),
                        _REQUEST_TIMEOUT_SECONDS,
                    )
                continue
            raise ProviderRateLimited(retry_after=retry_after)
        response.raise_for_status()
        return response
    raise ProviderRateLimited()


def _parse_vapi_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _oldest_vapi_cursor(calls: list[Any]) -> tuple[str | None, datetime | None]:
    oldest_raw: str | None = None
    oldest_dt: datetime | None = None
    for call in calls:
        if not isinstance(call, Mapping):
            continue
        raw = call.get("createdAt")
        if raw is None:
            raw = call.get("created_at")
        if not isinstance(raw, str) or not raw.strip():
            continue
        ts = raw.strip()
        parsed = _parse_vapi_timestamp(ts)
        if oldest_raw is None:
            oldest_raw, oldest_dt = ts, parsed
        elif parsed is not None and oldest_dt is not None:
            if parsed < oldest_dt:
                oldest_raw, oldest_dt = ts, parsed
        elif ts < oldest_raw:
            oldest_raw, oldest_dt = ts, parsed
    return oldest_raw, oldest_dt


def _vapi_list_pages(
    api_key: str,
    assistant_id: str,
    since: datetime,
    *,
    wanted_ids: set[str] | None = None,
    deadline: float | None = None,
    max_pages: int = _VAPI_DEFAULT_MAX_LIST_PAGES,
) -> tuple[list[Any] | None, bool]:
    collected: list[Any] = []
    seen_ids: set[str] = set()
    cursor: str | None = None
    cursor_dt: datetime | None = None
    headers = {"Authorization": f"Bearer {api_key}"}

    for page in range(max_pages):
        timeout = float(_REQUEST_TIMEOUT_SECONDS)
        if deadline is not None:
            left = deadline - time.monotonic()
            if page > 0 and left <= 0:
                return collected, True
            if left > 0:
                timeout = min(left, _REQUEST_TIMEOUT_SECONDS)

        params = {
            "assistantId": assistant_id,
            "createdAtGe": since.isoformat(),
            "limit": str(_VAPI_PAGE_LIMIT),
        }
        if cursor is not None:
            params["createdAtLt"] = cursor

        response = _vapi_get(
            _VAPI_CALLS_URL,
            params=params,
            headers=headers,
            timeout=timeout,
            deadline=deadline,
        )
        calls = response.json()
        if not isinstance(calls, list):
            if page == 0:
                return None, False
            return collected, True

        collected.extend(calls)
        if wanted_ids is not None:
            for call in calls:
                if isinstance(call, Mapping) and call.get("id"):
                    seen_ids.add(str(call["id"]))
            if wanted_ids.issubset(seen_ids):
                return collected, False

        if len(calls) < _VAPI_PAGE_LIMIT:
            return collected, False

        oldest_raw, oldest_dt = _oldest_vapi_cursor(calls)
        if oldest_raw is None or oldest_raw == cursor:
            return collected, True
        if oldest_dt is not None and cursor_dt is not None and oldest_dt >= cursor_dt:
            return collected, True
        cursor, cursor_dt = oldest_raw, oldest_dt

    return collected, True


def _job_secrets(job: HostedHarnessJob) -> dict[str, str]:
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_gateway import PlatformSecretResolver

    try:
        resolved = PlatformSecretResolver().resolve(job)
    except HostedHarnessError as error:
        logger.warning(
            "hosted_harness_cancel_provider_key_unavailable",
            job_id=str(job.id),
            code=error.code,
        )
        return {}
    return {str(alias).upper(): value for alias, value in resolved.items()}


def _livekit_rooms(job: HostedHarnessJob, config: Mapping[str, Any]) -> ProviderCalls:
    from simulate.services.phone_telephony import (
        HostedPhoneRoomCleanupError,
        cleanup_livekit_rooms,
    )

    url_alias, key_alias, secret_alias = LIVEKIT_ALIASES
    resolved = _job_secrets(job)
    url = str(resolved.get(url_alias) or config.get("livekit_url") or "").strip()
    api_key = str(resolved.get(key_alias) or "").strip()
    api_secret = str(resolved.get(secret_alias) or "").strip()
    if not (url and api_key and api_secret):
        return ProviderCalls.NO_KEY
    try:
        cleanup_livekit_rooms(
            room_prefixes=(f"harness-{str(job.id)[:8]}-",),
            url=url,
            api_key=api_key,
            api_secret=api_secret,
            customer_url=True,
        )
    except requests.HTTPError as error:
        if _key_rejected(error):
            return ProviderCalls.KEY_REJECTED
        _log_unreachable(job, _LIVEKIT, error)
        return ProviderCalls.UNREACHABLE
    except HostedPhoneRoomCleanupError as error:
        logger.warning(
            "hosted_harness_cancel_livekit_rooms_remain",
            job_id=str(job.id),
            error=type(error).__name__,
        )
        return ProviderCalls.ACTIVE
    except (requests.RequestException, ValueError) as error:
        _log_unreachable(job, _LIVEKIT, error)
        return ProviderCalls.UNREACHABLE
    return ProviderCalls.ENDED


def _vapi_calls(api_key: str, assistant_id: str, since: datetime) -> ProviderCalls:
    deadline = time.monotonic() + _call_read_budget_seconds(0)
    calls, truncated = _vapi_list_pages(api_key, assistant_id, since, deadline=deadline)
    if calls is None:
        return ProviderCalls.UNKNOWN
    if truncated:
        return ProviderCalls.TOO_MANY_CALLS
    ours = [
        call
        for call in calls
        if isinstance(call, Mapping) and call.get("type") == _VAPI_WEB_CALL
    ]
    if not ours:
        return ProviderCalls.NO_CALLS
    if any(call.get("status") not in _VAPI_ENDED for call in ours):
        return ProviderCalls.ACTIVE
    return ProviderCalls.ENDED


def _retell_calls(api_key: str, agent_id: str, since: datetime) -> ProviderCalls:
    response = requests.post(
        _RETELL_CALLS_URL,
        json={
            "filter_criteria": {
                "agent": [{"agent_id": agent_id}],
                "call_type": {"type": "enum", "op": "in", "value": ["web_call"]},
                "start_timestamp": {
                    "type": "number",
                    "op": "ge",
                    "value": int(since.timestamp() * 1000),
                },
            },
            "limit": _RETELL_PAGE_LIMIT,
        },
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=_REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    body = response.json()
    items = body.get("items") if isinstance(body, Mapping) else None
    if not isinstance(items, list):
        return ProviderCalls.UNKNOWN
    if body.get("has_more"):
        return ProviderCalls.TOO_MANY_CALLS
    if not items:
        return ProviderCalls.NO_CALLS
    if any(
        not isinstance(item, Mapping) or item.get("call_status") not in _RETELL_ENDED
        for item in items
    ):
        return ProviderCalls.ACTIVE
    return ProviderCalls.ENDED


def _known_calls(
    connector: str,
    api_key: str,
    target: str,
    since: datetime,
    call_ids: list[str],
    ended_ids: set[str],
) -> ProviderCalls:
    remaining = [call_id for call_id in call_ids if call_id not in ended_ids]
    if not remaining:
        return ProviderCalls.ENDED
    deadline = time.monotonic() + _call_read_budget_seconds(len(remaining))
    listed = (
        _vapi_statuses(
            api_key,
            target,
            since,
            wanted_ids=set(remaining),
            deadline=deadline,
            max_pages=_vapi_list_page_limit(len(remaining)),
        )
        if connector == "vapi"
        else _retell_statuses(api_key, target, since)
    )
    ended = _VAPI_ENDED if connector == "vapi" else _RETELL_ENDED
    read_one = _vapi_status if connector == "vapi" else _retell_status
    not_found = False
    for call_id in remaining:
        status = listed.get(call_id)
        if status is None:
            left = deadline - time.monotonic()
            if left <= 0:
                return ProviderCalls.UNREACHABLE
            try:
                status = read_one(api_key, call_id, min(left, _REQUEST_TIMEOUT_SECONDS))
            except requests.HTTPError as error:
                if error.response is None or error.response.status_code != 404:
                    raise
                not_found = True
                continue
        elif status not in ended:
            status = _status_read_again(read_one, api_key, call_id, deadline, status)
        if status not in ended:
            return ProviderCalls.ACTIVE
        ended_ids.add(call_id)
    return ProviderCalls.CALL_NOT_FOUND if not_found else ProviderCalls.ENDED


def _status_read_again(
    read_one: Callable[[str, str, float], str],
    api_key: str,
    call_id: str,
    deadline: float,
    listed: str,
) -> str:
    left = deadline - time.monotonic()
    if left <= 0:
        return listed
    try:
        return read_one(api_key, call_id, min(left, _REQUEST_TIMEOUT_SECONDS))
    except (requests.RequestException, ValueError):
        return listed


def _vapi_statuses(
    api_key: str,
    assistant_id: str,
    since: datetime,
    *,
    wanted_ids: set[str] | None = None,
    deadline: float | None = None,
    max_pages: int = _VAPI_DEFAULT_MAX_LIST_PAGES,
) -> dict[str, str]:
    calls, _ = _vapi_list_pages(
        api_key,
        assistant_id,
        since,
        wanted_ids=wanted_ids,
        deadline=deadline,
        max_pages=max_pages,
    )
    return {
        str(call["id"]): str(call.get("status") or "")
        for call in (calls if isinstance(calls, list) else [])
        if isinstance(call, Mapping) and call.get("id")
    }


def _retell_statuses(api_key: str, agent_id: str, since: datetime) -> dict[str, str]:
    response = requests.post(
        _RETELL_CALLS_URL,
        json={
            "filter_criteria": {
                "agent": [{"agent_id": agent_id}],
                "start_timestamp": {
                    "type": "number",
                    "op": "ge",
                    "value": int(since.timestamp() * 1000),
                },
            },
            "limit": _RETELL_PAGE_LIMIT,
        },
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=_REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    body = response.json()
    items = body.get("items") if isinstance(body, Mapping) else None
    return {
        str(item["call_id"]): str(item.get("call_status") or "")
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, Mapping) and item.get("call_id")
    }


def _vapi_status(api_key: str, call_id: str, timeout: float) -> str:
    response = _vapi_get(
        f"{_VAPI_CALLS_URL}/{call_id}",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=timeout,
        deadline=time.monotonic() + timeout,
    )
    call = response.json()
    return str(call.get("status") or "") if isinstance(call, Mapping) else ""


def _retell_status(api_key: str, call_id: str, timeout: float) -> str:
    response = requests.get(
        f"{_RETELL_CALL_URL}/{call_id}",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=timeout,
    )
    response.raise_for_status()
    call = response.json()
    return str(call.get("call_status") or "") if isinstance(call, Mapping) else ""
