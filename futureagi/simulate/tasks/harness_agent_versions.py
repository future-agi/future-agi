from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import structlog
from django.db import close_old_connections

from simulate.temporal.constants import READING_ACTIVITY_TIMEOUT_SECONDS
from tfc.temporal.drop_in import temporal_activity

if TYPE_CHECKING:
    from simulate.services.agent_reading_sandbox import ReadOutcome

__all__ = [
    "DESIGN_READING_DEADLINE_SECONDS",
    "preflight_harness_agent_version",
    "read_agent_for_design_review",
    "read_harness_agent_version_contract",
    "read_harness_agent_version_document",
    "schedule_agent_contract_reading",
    "schedule_agent_document_reading",
    "schedule_agent_preflight",
    "schedule_design_reading",
    "sweep_held_builds",
    "sweep_stale_design_readings",
]

logger = structlog.get_logger(__name__)


@temporal_activity(time_limit=600, max_retries=3, queue="simulation_runner")
def preflight_harness_agent_version(version_id: str) -> str:
    """Check one agent version; the input is its id only, values are read here."""
    from simulate.models import AgentVersion
    from simulate.services.harness_agent_versions import preflight_agent_version

    close_old_connections()
    try:
        version = AgentVersion._base_manager.filter(id=version_id).first()
        if version is None:
            return "missing"
        return preflight_agent_version(version).status
    finally:
        close_old_connections()


def schedule_agent_preflight(version_id: Any):
    """Start the check; requests for one version coalesce while one is running."""
    from temporalio.common import WorkflowIDConflictPolicy

    return preflight_harness_agent_version.apply_async(
        args=[str(version_id)],
        task_id=f"harness-agent-preflight-{version_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


@temporal_activity(
    time_limit=READING_ACTIVITY_TIMEOUT_SECONDS,
    max_retries=1,
    queue="simulation_runner",
)
def read_harness_agent_version_document(
    version_id: str, *, capacity_hops: int = 0
) -> str:
    """Read an environment-made agent version only to store its document; the
    version's check and its environments never wait for it. A version on its
    parent's code takes the parent's document instead of a reading. Every check
    start schedules it while no document is stored; each schedule is a new
    workflow run, which its retry and any request while it runs share. The
    reading's charge is keyed by that run, as a check's is by its own."""
    from simulate.services.agent_reading_sandbox import (
        capacity_wait_mode,
        read_version,
    )
    from simulate.services.agent_version_steps import (
        reuse_parent_reading,
        skips_unread_credentials_reading,
    )
    from simulate.services.sandbox_admission import AgentReadingCapacityDeferred
    from tfc.logging.temporal.context import try_activity_info

    close_old_connections()
    try:
        if reuse_parent_reading(version_id) is not None:
            return "reused"
        if skips_unread_credentials_reading(version_id):
            return "skipped"
        info = try_activity_info()
        try:
            with capacity_wait_mode(
                deadline_monotonic=time.monotonic() + READING_ACTIVITY_TIMEOUT_SECONDS
            ):
                return read_version(
                    version_id,
                    document_only=True,
                    check_id=info.workflow_run_id if info else None,
                ).status
        except AgentReadingCapacityDeferred:
            if capacity_hops < 4:
                read_harness_agent_version_document.apply_async(
                    args=[str(version_id)],
                    kwargs={"capacity_hops": capacity_hops + 1},
                    task_id=f"harness-agent-document-{version_id}-cap-{uuid.uuid4().hex[:8]}",
                    start_delay=timedelta(seconds=30),
                )
            return "capacity_deferred"
    finally:
        close_old_connections()


def schedule_agent_document_reading(version_id: Any):
    """Start the reading; one runs per version at a time."""
    from temporalio.common import WorkflowIDConflictPolicy

    return read_harness_agent_version_document.apply_async(
        args=[str(version_id)],
        task_id=f"harness-agent-document-{version_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


DESIGN_READING_ATTEMPTS = 2
DESIGN_READING_DEADLINE_SECONDS = (
    READING_ACTIVITY_TIMEOUT_SECONDS * DESIGN_READING_ATTEMPTS + 300
)
_CRASHED_MESSAGE = (
    "Reading the agent stopped before it finished. Retry to read it again."
)


_MAX_SAFE_LOG_LABEL_LEN = 80
_CONTRACT_READ_LOCK_PREFIX = "simulate:agent-contract-read:"
_CONTRACT_READ_OUTCOME_PREFIX = "simulate:agent-contract-read-outcome:"
_CONTRACT_READ_LOCK_TTL_SECONDS = 90
_CONTRACT_READ_LOCK_REFRESH_SECONDS = 30.0
_CONTRACT_READ_OUTCOME_TTL_SECONDS = 120
_CONTRACT_READ_WAIT_POLL_SECONDS = 2.0
_CONTRACT_READ_MAX_WAIT_SECONDS = max(60, READING_ACTIVITY_TIMEOUT_SECONDS // 2)
_RELEASE_LOCK_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
_REFRESH_LOCK_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('pexpire', KEYS[1], tonumber(ARGV[2])) else return 0 end"
)


def _contract_read_lock_key(version_id: str) -> str:
    return f"{_CONTRACT_READ_LOCK_PREFIX}{version_id}"


def _contract_read_outcome_key(version_id: str) -> str:
    return f"{_CONTRACT_READ_OUTCOME_PREFIX}{version_id}"


def _heartbeat_waiting_contract_read() -> None:
    try:
        from temporalio import activity

        if activity.in_activity():
            activity.heartbeat("waiting_for_agent_contract_read")
    except Exception:  # noqa: BLE001 - heartbeating is best-effort outside Temporal
        logger.debug("agent_contract_read_heartbeat_skipped", exc_info=True)


def _refresh_contract_read_lease(version_id: str, owner_token: str) -> bool | None:
    """Refresh the held lease TTL.

    Returns ``True`` when refreshed, ``False`` when ownership was lost
    (token mismatch / Lua returned ``0``), and ``None`` on transient cache
    errors so the refresher thread retries on the next tick.
    """
    from django.core.cache import cache

    lock_key = _contract_read_lock_key(version_id)
    try:
        cache_client = getattr(cache, "client", None)
        get_client = getattr(cache_client, "get_client", None)
        encode = getattr(cache_client, "encode", None)
        make_key = getattr(cache, "make_key", None)
        if callable(get_client) and callable(encode) and callable(make_key):
            redis_client = get_client(write=True)
            refreshed = redis_client.eval(
                _REFRESH_LOCK_LUA,
                1,
                make_key(lock_key),
                encode(owner_token),
                int(_CONTRACT_READ_LOCK_TTL_SECONDS * 1000),
            )
            return bool(refreshed)
        if cache.get(lock_key) != owner_token:
            return False
        touch = getattr(cache, "touch", None)
        if callable(touch):
            return bool(touch(lock_key, timeout=_CONTRACT_READ_LOCK_TTL_SECONDS))
        cache.set(lock_key, owner_token, timeout=_CONTRACT_READ_LOCK_TTL_SECONDS)
        return True
    except Exception:  # noqa: BLE001 - transient cache errors are retried on next tick
        logger.warning(
            "agent_contract_read_lock_refresh_failed",
            agent_version_id=version_id,
            exc_info=True,
        )
        return None


def _start_contract_read_lease_refresher(
    version_id: str, owner_token: str | None
) -> tuple[threading.Event, threading.Thread | None]:
    stop_event = threading.Event()
    if owner_token is None:
        return stop_event, None

    def _keep_alive() -> None:
        while not stop_event.wait(_CONTRACT_READ_LOCK_REFRESH_SECONDS):
            if _refresh_contract_read_lease(version_id, owner_token) is False:
                logger.warning(
                    "agent_contract_read_lock_lost",
                    agent_version_id=version_id,
                )
                return

    thread = threading.Thread(
        target=_keep_alive,
        name=f"contract-read-lease-{version_id}",
        daemon=True,
    )
    thread.start()
    return stop_event, thread


def _store_shared_contract_read_outcome(version_id: str, outcome: ReadOutcome) -> None:
    from django.core.cache import cache

    payload = {
        "status": outcome.status,
        "code": outcome.code,
        "message": outcome.message,
        "retryable": bool(outcome.retryable),
        "commit_sha": outcome.commit_sha,
    }
    try:
        cache.set(
            _contract_read_outcome_key(version_id),
            payload,
            timeout=_CONTRACT_READ_OUTCOME_TTL_SECONDS,
        )
    except Exception:  # noqa: BLE001 - shared outcome is best-effort
        logger.warning(
            "agent_contract_read_outcome_store_failed",
            agent_version_id=version_id,
            exc_info=True,
        )


def _load_shared_contract_read_outcome(version_id: str) -> dict[str, Any] | None:
    from django.core.cache import cache

    try:
        raw = cache.get(_contract_read_outcome_key(version_id))
    except Exception:  # noqa: BLE001 - shared outcome is best-effort
        logger.warning(
            "agent_contract_read_outcome_load_failed",
            agent_version_id=version_id,
            exc_info=True,
        )
        return None
    return raw if isinstance(raw, dict) else None


def _clear_shared_contract_read_outcome(version_id: str) -> None:
    from django.core.cache import cache

    with suppress(Exception):
        cache.delete(_contract_read_outcome_key(version_id))


def _acquire_contract_read_lease(
    version_id: str,
    *,
    still_wanted: Callable[[], bool] | None = None,
) -> tuple[str | None, bool, bool]:
    """Serialize concurrent contract readings for the same agent version.

    Each attempt generates a unique per-attempt token so a Temporal retry
    cannot steal an active lease from an earlier attempt still running in its
    sync thread; a dead leader frees its lease automatically when the 90s TTL
    expires.

    Returns ``(owner_token, stopped, waited)``. ``owner_token`` is ``None``
    when the cache backend is unavailable or the bounded wait deadline elapsed
    (fail-open without a lease). ``stopped`` is ``True`` when ``still_wanted``
    turned ``False`` while waiting for an in-flight reading to finish.
    """
    from django.core.cache import cache

    lock_key = _contract_read_lock_key(version_id)
    token = uuid.uuid4().hex
    deadline = time.monotonic() + _CONTRACT_READ_MAX_WAIT_SECONDS
    waited = False

    while True:
        try:
            acquired = bool(
                cache.add(
                    lock_key,
                    token,
                    timeout=_CONTRACT_READ_LOCK_TTL_SECONDS,
                )
            )
        except Exception:  # noqa: BLE001 - cache outage must not block agent readings
            logger.warning(
                "agent_contract_read_lock_unavailable",
                agent_version_id=version_id,
                exc_info=True,
            )
            return None, False, waited
        if acquired:
            return token, False, waited
        if not waited:
            waited = True
            logger.info(
                "agent_contract_read_waiting_for_in_flight",
                agent_version_id=version_id,
            )
        if still_wanted is not None and not still_wanted():
            return None, True, waited
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # Bounded wait elapsed: fail open without a lease so the follower
            # can still check the shared outcome / run with its remaining
            # activity timeout budget instead of stalling until cancellation.
            return None, False, waited
        _heartbeat_waiting_contract_read()
        time.sleep(min(_CONTRACT_READ_WAIT_POLL_SECONDS, remaining))
        if still_wanted is not None and not still_wanted():
            return None, True, waited


def _release_contract_read_lease(version_id: str, owner_token: str | None) -> None:
    if owner_token is None:
        return
    from django.core.cache import cache

    lock_key = _contract_read_lock_key(version_id)
    try:
        cache_client = getattr(cache, "client", None)
        get_client = getattr(cache_client, "get_client", None)
        encode = getattr(cache_client, "encode", None)
        make_key = getattr(cache, "make_key", None)
        if callable(get_client) and callable(encode) and callable(make_key):
            redis_client = get_client(write=True)
            redis_client.eval(
                _RELEASE_LOCK_LUA, 1, make_key(lock_key), encode(owner_token)
            )
            return
        if cache.get(lock_key) == owner_token:
            cache.delete(lock_key)
    except Exception:  # noqa: BLE001 - lease expires automatically on cache errors
        logger.warning(
            "agent_contract_read_lock_release_failed",
            agent_version_id=version_id,
            exc_info=True,
        )


def _retries_left(info) -> bool:
    return info is not None and info.attempt < DESIGN_READING_ATTEMPTS


def _safe_short_label(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split()).strip()
    if not cleaned:
        return None
    return cleaned[:_MAX_SAFE_LOG_LABEL_LEN]


def _safe_outcome_log_fields(
    outcome: ReadOutcome, *, info: Any, duration_ms: int
) -> dict[str, Any]:
    from simulate.services.agent_reading import gateway_failure_kind

    details = outcome.details if isinstance(outcome.details, dict) else {}
    raw_status = details.get("status")
    if raw_status is None:
        raw_status = details.get("status_code")
    status_code = (
        raw_status
        if isinstance(raw_status, int) and not isinstance(raw_status, bool)
        else None
    )
    fields: dict[str, Any] = {
        "code": outcome.code,
        "retryable": outcome.retryable,
        "attempt": int(getattr(info, "attempt", 1) or 1),
        "max_attempts": DESIGN_READING_ATTEMPTS,
        "duration_ms": duration_ms,
    }
    if status_code is not None:
        fields["status_code"] = status_code
        kind = gateway_failure_kind(status_code, details=details)
        if kind is not None:
            fields["gateway_failure_kind"] = kind
    error_type = _safe_short_label(details.get("error_type") or details.get("type"))
    if error_type is not None:
        fields["error_type"] = error_type
    reason = _safe_short_label(details.get("reason") or details.get("code"))
    if reason is not None:
        fields["reason"] = reason
    return fields


def _read_contract(
    version_id: str,
    *,
    still_wanted: Callable[[], bool] | None = None,
    wait_still_wanted: Callable[[], bool] | None = None,
    **context: str,
) -> ReadOutcome:
    from simulate.services.agent_reading_sandbox import (
        CRASHED,
        READING_STOPPED,
        ReadOutcome,
        read_version_contract,
    )
    from simulate.services.sandbox_admission import AgentReadingCapacityDeferred
    from tfc.logging.temporal.context import try_activity_info

    info = try_activity_info()
    started = time.monotonic()
    owner_token, stopped, waited = _acquire_contract_read_lease(
        version_id,
        still_wanted=wait_still_wanted
        if wait_still_wanted is not None
        else still_wanted,
    )
    if stopped:
        logger.info("design_reading_stopped", agent_version_id=version_id, **context)
        return ReadOutcome("failed", code=READING_STOPPED, retryable=False)
    stop_refresh, refresh_thread = _start_contract_read_lease_refresher(
        version_id, owner_token
    )
    try:
        shared_outcome = _load_shared_contract_read_outcome(version_id)
        if shared_outcome is not None and shared_outcome.get("status") == "failed":
            if waited and not shared_outcome.get("retryable"):
                return ReadOutcome(
                    "failed",
                    code=str(shared_outcome.get("code") or ""),
                    message=str(shared_outcome.get("message") or ""),
                    retryable=False,
                )
            _clear_shared_contract_read_outcome(version_id)
        outcome = read_version_contract(
            version_id,
            check_id=info.workflow_run_id if info else None,
            environment_id=context.get("environment_id"),
            still_wanted=still_wanted,
        )
        if (
            outcome.status == "skipped"
            and outcome.code == "already_stored"
            and not outcome.commit_sha
            and shared_outcome is not None
            and shared_outcome.get("commit_sha")
        ):
            outcome = replace(outcome, commit_sha=str(shared_outcome["commit_sha"]))
        elif (
            outcome.status == "stored"
            or (outcome.status != "failed" and outcome.commit_sha)
            or (outcome.status == "failed" and outcome.code != READING_STOPPED)
        ):
            _store_shared_contract_read_outcome(version_id, outcome)
    except AgentReadingCapacityDeferred:
        raise
    except Exception as exc:
        if getattr(exc, "code", "") == READING_STOPPED:
            logger.info(
                "design_reading_stopped", agent_version_id=version_id, **context
            )
            return ReadOutcome("failed", code=READING_STOPPED, retryable=False)
        retryable = bool(getattr(exc, "retryable", True))
        if retryable and _retries_left(info):
            raise
        if (
            context.get("environment_id")
            and getattr(exc, "code", None) == "source_archive_too_large"
            and (getattr(exc, "details", None) or {}).get("source_ref_kind") == "branch"
        ):
            # Finish this reading now, but let the user read the branch after a push.
            retryable = True
        logger.warning(
            "design_reading_crashed",
            agent_version_id=version_id,
            exc_info=True,
            **context,
        )
        crashed_outcome = ReadOutcome(
            "failed",
            code=str(getattr(exc, "code", "") or CRASHED),
            message=str(getattr(exc, "message", "") or _CRASHED_MESSAGE),
            retryable=retryable,
        )
        _store_shared_contract_read_outcome(version_id, crashed_outcome)
        return crashed_outcome
    finally:
        stop_refresh.set()
        if refresh_thread is not None:
            refresh_thread.join(timeout=1.0)
        _release_contract_read_lease(version_id, owner_token)
    if outcome.status == "failed":
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        log_fields = _safe_outcome_log_fields(
            outcome, info=info, duration_ms=duration_ms
        )
        if outcome.retryable and _retries_left(info):
            logger.warning(
                "design_reading_retryable_failure",
                agent_version_id=version_id,
                **context,
                **log_fields,
            )
            raise RuntimeError(outcome.code)
        logger.error(
            "design_reading_terminal_failure",
            agent_version_id=version_id,
            **context,
            **log_fields,
        )
    return outcome


@temporal_activity(
    time_limit=READING_ACTIVITY_TIMEOUT_SECONDS,
    max_retries=DESIGN_READING_ATTEMPTS - 1,
    queue="simulation_runner",
)
def read_agent_for_design_review(job_id: str) -> str:
    from simulate.services.agent_reading_sandbox import capacity_wait_mode
    from simulate.services.harness_design_review import (
        any_reading_waiting,
        open_review_after_reading,
        reading_version_id,
    )
    from simulate.services.sandbox_admission import AgentReadingCapacityDeferred

    close_old_connections()
    try:
        version_id = reading_version_id(job_id)
        if version_id is None:
            return "closed"
        try:
            with capacity_wait_mode(
                environment_id=str(job_id),
                deadline_monotonic=time.monotonic() + READING_ACTIVITY_TIMEOUT_SECONDS,
            ):
                outcome = _read_contract(
                    version_id,
                    environment_id=job_id,
                    still_wanted=lambda: any_reading_waiting(version_id, job_id=job_id),
                    wait_still_wanted=lambda: (
                        reading_version_id(job_id) == str(version_id)
                    ),
                )
        except AgentReadingCapacityDeferred:
            return "capacity_deferred"
        failed = outcome.status == "failed"
        return open_review_after_reading(
            job_id,
            code=outcome.code if failed else "",
            message=outcome.message if failed else "",
            retryable=outcome.retryable,
            commit_sha=outcome.commit_sha,
        )
    finally:
        close_old_connections()


def schedule_design_reading(job_id: Any):
    from temporalio.common import WorkflowIDConflictPolicy

    return read_agent_for_design_review.apply_async(
        args=[str(job_id)],
        task_id=f"harness-design-reading-{job_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


@temporal_activity(
    time_limit=READING_ACTIVITY_TIMEOUT_SECONDS,
    max_retries=DESIGN_READING_ATTEMPTS - 1,
    queue="simulation_runner",
)
def read_harness_agent_version_contract(
    version_id: str,
    preparation_id: str | None = None,
    *,
    capacity_hops: int = 0,
) -> str:
    from simulate.services.agent_reading_sandbox import capacity_wait_mode
    from simulate.services.sandbox_admission import AgentReadingCapacityDeferred

    close_old_connections()
    try:
        try:
            with capacity_wait_mode(
                deadline_monotonic=time.monotonic() + READING_ACTIVITY_TIMEOUT_SECONDS
            ):
                outcome = _read_contract(version_id)
        except AgentReadingCapacityDeferred:
            if capacity_hops < 4:
                read_harness_agent_version_contract.apply_async(
                    args=[str(version_id), preparation_id]
                    if preparation_id
                    else [str(version_id)],
                    kwargs={"capacity_hops": capacity_hops + 1},
                    task_id=f"harness-agent-contract-{version_id}-cap-{uuid.uuid4().hex[:8]}",
                    start_delay=timedelta(seconds=30),
                )
            elif preparation_id is not None:
                from simulate.services.ready_agent_reading import (
                    finish_ready_agent_reading,
                )

                finish_ready_agent_reading(
                    version_id,
                    preparation_id,
                    failed=True,
                    message=(
                        "Reading the agent timed out waiting for sandbox capacity. "
                        "Retry to prepare it again."
                    ),
                )
            return "capacity_deferred"
        if preparation_id is not None:
            from simulate.services.ready_agent_reading import finish_ready_agent_reading

            finish_ready_agent_reading(
                version_id,
                preparation_id,
                failed=outcome.status == "failed",
                message=outcome.message,
            )
        if outcome.status == "failed":
            logger.warning(
                "agent_contract_reading_failed",
                agent_version_id=version_id,
                code=outcome.code,
                retryable=outcome.retryable,
            )
        _tell_first_builds(version_id, outcome)
        return outcome.status
    finally:
        close_old_connections()


def _tell_first_builds(version_id: str, outcome: ReadOutcome) -> None:
    from simulate.services.harness_versioning.first_build import after_version_read

    read = outcome.status != "failed" and outcome.code != "not_found"
    try:
        after_version_read(version_id, read=read)
    except Exception:  # noqa: BLE001 - the next reconcile reads the version again
        logger.warning(
            "first_build_offer_not_refreshed",
            agent_version_id=version_id,
            exc_info=True,
        )


def schedule_agent_contract_reading(
    version_id: Any, *, preparation_id: str | None = None
):
    from temporalio.common import WorkflowIDConflictPolicy

    return read_harness_agent_version_contract.apply_async(
        args=[str(version_id), preparation_id] if preparation_id else [str(version_id)],
        task_id=f"harness-agent-contract-{version_id}"
        + (f"-{preparation_id}" if preparation_id else ""),
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


@temporal_activity(time_limit=300, max_retries=0, queue="default")
def sweep_stale_design_readings() -> dict[str, int]:
    from simulate.services.harness_design_review import sweep_stale_readings

    close_old_connections()
    try:
        return sweep_stale_readings()
    finally:
        close_old_connections()


@temporal_activity(time_limit=300, max_retries=0, queue="default")
def sweep_held_builds() -> dict[str, int]:
    from simulate.services.harness_held_builds import sweep_held_builds as sweep

    close_old_connections()
    try:
        return sweep()
    finally:
        close_old_connections()
