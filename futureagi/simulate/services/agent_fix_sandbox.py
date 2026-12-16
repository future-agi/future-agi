"""The sandbox the improvement engine runs in during a fix: launch it, watch it, release it.

AgentFixWorkflow calls each function as one step; each decides what the platform saw."""

import secrets
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID

import httpx
import structlog
from django.conf import settings
from django.db import InterfaceError, OperationalError, connection, transaction
from django.db.models import Count, F
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.models import AgentFixRun, SandboxSlot
from simulate.pydantic_schemas.agent_fix import EngineCapability, EngineModels
from simulate.selectors.agent_fix import (
    ENGINE_SLOT_Q,
    fair_share_pick,
    fix_deadline,
    queue_deadline,
    recent_lost_models,
    resume_segment,
)
from simulate.services.agent_fix_runs import (
    close_fix_run,
    schedule_org_queue_changed,
    stop_if_budget_exhausted,
)
from simulate.services.harness_usage import effective_org_max_running
from simulate.services.hosted_harness import HostedHarnessError, hash_secret
from simulate.services.hosted_harness_diagnostics import (
    cache_attempt_redaction_values,
    cached_attempt_redaction_values,
    forget_attempt_redaction_values,
    persist_ephemeral_diagnostics,
    redact_log_text,
)
from simulate.services.hosted_harness_gateway import (
    _CHAT_RUNTIME_PATH,
    _hostname_from_url,
    _validate_resolved_egress_domains,
)
from simulate.services.hosted_harness_ingress import public_base_url
from simulate.services.hosted_sandbox import (
    E2BSandboxRuntimeProvider,
    SandboxCapacityError,
    SandboxCommandRequest,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    SandboxRuntimeProvider,
    get_sandbox_provider,
)
from simulate.services.sandbox_admission import (
    ACQUIRING_LEASE_SECONDS,
    acquire_platform_slot,
    activate_slot,
    pre_resolve_waiting_org_limits,
    refresh_acquiring_lease,
    release_acquiring_slot,
    release_slot,
    release_slot_by_provider_ref,
    renew_slot_lease,
    set_provider_cooldown,
    slot_lease_heartbeat,
)
from simulate.services.sandbox_limits import effective_platform_limit
from simulate.temporal.client import signal_agent_fix_admitted
from simulate.temporal.types.agent_fix import AgentFixLaunch, Observation
from simulate.utils.websocket_notifications import schedule_epoch_update

logger = structlog.get_logger(__name__)

CAPABILITY_PATH = "/run/futureagi/agent-fix.json"
_EXIT_OUTPUT_CHARS = 4000
ENGINE_SESSION = "agent-fix-engine"
# Every watch renews the sandbox for this long, so a sandbox the platform lost
# track of deletes itself soon after.
LEASE_SECONDS = 20 * 60
_PROVIDER_TIMEOUT_SECONDS = 15
_RUNNING_DIAGNOSTICS_INTERVAL_SECONDS = 60
# What a later look can outlive: the sandbox API, the network or the database briefly
# unavailable. SandboxProviderConfigurationError is a SandboxProviderError but is not.
_TRANSIENT_WATCH_ERRORS = (
    SandboxProviderError,
    httpx.TransportError,
    OperationalError,
    InterfaceError,
)


@dataclass(frozen=True)
class EngineCredentials:
    token: str
    expires_at: datetime


def _redaction_cache_key(fix_run_id: Any, attempt: int) -> str:
    return f"epoch:{fix_run_id}:{attempt}"


def _agent_fix_platform_cap() -> int:
    platform_limit = effective_platform_limit()
    half_cap = max(1, platform_limit // 2) if platform_limit >= 2 else 1
    return min(int(settings.AGENT_FIX_MAX_RUNNING), half_cap)


def _revert_for_capacity_wait(
    fix_run_id: Any,
    *,
    claimed_now: bool,
    prior_started_at: datetime | None = None,
    prior_segment_started_at: Any = None,
) -> None:
    now = timezone.now()
    with transaction.atomic():
        locked = (
            AgentFixRun.no_workspace_objects.select_for_update()
            .filter(id=fix_run_id)
            .first()
        )
        if locked is None:
            return
        notes = dict(locked.engine_notes or {})
        if not notes.get("capacity_wait_started_at"):
            notes["capacity_wait_started_at"] = now.isoformat()
        fields = ["engine_notes", "updated_at"]
        if claimed_now and locked.state == AgentFixRun.State.RUNNING:
            locked.state = AgentFixRun.State.QUEUED
            fields.append("state")
            if prior_started_at is None:
                locked.started_at = None
                fields.append("started_at")
            if prior_segment_started_at is None:
                notes.pop("segment_started_at", None)
            else:
                notes["segment_started_at"] = prior_segment_started_at
        locked.engine_notes = notes
        locked.save(update_fields=fields)


def _clear_capacity_wait_marker(fix_run_id: Any) -> None:
    now = timezone.now()
    with transaction.atomic():
        locked = (
            AgentFixRun.no_workspace_objects.select_for_update()
            .filter(id=fix_run_id)
            .first()
        )
        if locked is None:
            return
        notes = dict(locked.engine_notes or {})
        started_raw = notes.pop("capacity_wait_started_at", None)
        if not started_raw:
            return
        started = parse_datetime(str(started_raw))
        elapsed = (
            max(0.0, (now - started).total_seconds()) if started is not None else 0.0
        )
        notes["capacity_wait_seconds"] = (
            float(notes.get("capacity_wait_seconds") or 0.0) + elapsed
        )
        locked.engine_notes = notes
        locked.save(update_fields=["engine_notes", "updated_at"])


def launch(fix_run_id: str, *, segment: int | None = None) -> AgentFixLaunch:
    """Start the fix's engine in a new sandbox: the first time, or again after the previous
    engine died. Says why instead when there is none."""
    prior_row = (
        AgentFixRun.no_workspace_objects.filter(id=fix_run_id)
        .values("started_at", "engine_notes")
        .first()
    )
    prior_started_at = prior_row["started_at"] if prior_row is not None else None
    prior_notes = (
        prior_row["engine_notes"]
        if prior_row is not None and isinstance(prior_row["engine_notes"], Mapping)
        else {}
    )
    prior_segment_started_at = prior_notes.get("segment_started_at")
    refusal, claimed_now = _claim(fix_run_id, segment=segment)
    if refusal is not None:
        return AgentFixLaunch(observation=refusal)
    fix_run = AgentFixRun.no_workspace_objects.get(id=fix_run_id)
    if segment is not None and resume_segment(fix_run) != segment:
        logger.info(
            "agent_fix_launch_stale_segment",
            fix_run=str(fix_run.id),
            expected_segment=segment,
            current_segment=resume_segment(fix_run),
        )
        return AgentFixLaunch(observation=Observation.ENDED)
    if fix_run.sandbox_ref:
        release(fix_run_id, segment=segment, release_acquiring=False)
        fix_run.refresh_from_db()
    provider = _provider()
    spec = _launch_spec(fix_run, provider)
    notes = fix_run.engine_notes if isinstance(fix_run.engine_notes, dict) else {}
    wait_started = (
        parse_datetime(str(notes.get("capacity_wait_started_at") or ""))
        if notes.get("capacity_wait_started_at")
        else None
    )
    org_limits = pre_resolve_waiting_org_limits()
    slot = acquire_platform_slot(
        SandboxSlot.Kind.AGENT_FIX,
        str(fix_run.id),
        organization_id=fix_run.organization_id,
        lease_seconds=ACQUIRING_LEASE_SECONDS,
        max_kind_concurrent=_agent_fix_platform_cap(),
        caller_enqueued_at=wait_started or fix_run.created_at,
        pre_resolved_org_limits=org_limits,
    )
    if slot is None:
        _revert_for_capacity_wait(
            fix_run.id,
            claimed_now=claimed_now,
            prior_started_at=prior_started_at,
            prior_segment_started_at=prior_segment_started_at,
        )
        return AgentFixLaunch(observation=Observation.WAITING, capacity_wait=True)
    try:
        _clear_capacity_wait_marker(fix_run.id)
        refresh_acquiring_lease(slot.id, ttl_seconds=ACQUIRING_LEASE_SECONDS)
        with slot_lease_heartbeat(
            slot.id, acquiring=True, lease_seconds=ACQUIRING_LEASE_SECONDS
        ):
            sandbox = provider.create(spec, timeout=provider.create_timeout_seconds)
    except SandboxCapacityError as exc:
        if exc.unverified_sandbox_id:
            activate_slot(
                slot.id,
                provider_ref=exc.unverified_sandbox_id,
                ttl_seconds=LEASE_SECONDS,
                kind=SandboxSlot.Kind.AGENT_FIX,
                owner_id=str(fix_run.id),
                organization_id=fix_run.organization_id,
            )
        else:
            release_slot(slot.id, reason="rate_limited")
        set_provider_cooldown(float(exc.retry_after_seconds or 5.0))
        _revert_for_capacity_wait(
            fix_run.id,
            claimed_now=claimed_now,
            prior_started_at=prior_started_at,
            prior_segment_started_at=prior_segment_started_at,
        )
        return AgentFixLaunch(observation=Observation.WAITING, capacity_wait=True)
    except Exception as exc:
        unverified_id = getattr(exc, "unverified_sandbox_id", None)
        if unverified_id:
            activate_slot(
                slot.id,
                provider_ref=unverified_id,
                ttl_seconds=LEASE_SECONDS,
                kind=SandboxSlot.Kind.AGENT_FIX,
                owner_id=str(fix_run.id),
                organization_id=fix_run.organization_id,
            )
        else:
            release_slot(slot.id, reason="create_failed")
        raise
    activate_slot(
        slot.id,
        provider_ref=str(sandbox.id),
        ttl_seconds=LEASE_SECONDS,
        kind=SandboxSlot.Kind.AGENT_FIX,
        owner_id=str(fix_run.id),
        organization_id=fix_run.organization_id,
    )
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        sandbox_ref=sandbox.id, updated_at=timezone.now()
    )
    credentials = rotate_credentials(fix_run.id, segment=segment)
    if credentials is None:
        # The user stopped the run while its sandbox was created; the workflow deletes it.
        return AgentFixLaunch(observation=Observation.STOPPING)
    next_attempt = int(fix_run.sandbox_attempt or 0) + 1
    # Best-effort exact-token redaction within the launching worker process; in
    # addition, the ``fagi_ep_`` prefix lets ``hosted_harness_diagnostics._redact``
    # scrub bare token echoes on any Temporal worker even with an empty cache.
    cache_attempt_redaction_values(
        _redaction_cache_key(fix_run.id, next_attempt), [credentials.token]
    )
    api_base = f"{_public_base_url()}/simulate/api/agent-fix-engine/{fix_run.id}/"
    capability = EngineCapability(
        fix_run_id=str(fix_run.id),
        api_base=api_base,
        token=credentials.token,
        expires_at=credentials.expires_at.isoformat(),
        # The engine's model calls go through its fix's own API on the same token: the
        # platform forwards them with its own key and meters them (agent_fix_models).
        models=EngineModels(base_url=f"{api_base}v1", api_key=credentials.token),
    )
    command_id = _start_engine(sandbox, capability)
    # Only a started engine uses up one of the run's attempts; a launch that failed
    # before this point is the workflow's to retry.
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        sandbox_attempt=F("sandbox_attempt") + 1, updated_at=timezone.now()
    )
    _save_fix_engine_notes(fix_run.id, sandbox_command_id=command_id)
    logger.info("agent_fix_engine_started", fix_run=str(fix_run.id), sandbox=sandbox.id)
    return AgentFixLaunch(observation=Observation.RUNNING, command_id=command_id)


def _save_fix_engine_notes(
    fix_run_id: Any,
    *,
    diagnostics: dict[str, Any] | None = None,
    sandbox_command_id: str | None = None,
    attempt: int | None = None,
    cleaned_at: datetime | None = None,
) -> None:
    """Merge diagnostics metadata into ``AgentFixRun.engine_notes`` without dropping keys.

    Never overwrites an existing ``_diagnostics`` record with ``None``.
    """
    if diagnostics is None and sandbox_command_id is None and cleaned_at is None:
        return
    try:
        with transaction.atomic():
            locked = (
                AgentFixRun.no_workspace_objects.select_for_update()
                .only("id", "engine_notes")
                .filter(id=fix_run_id)
                .first()
            )
            if locked is None:
                return
            notes = dict(locked.engine_notes or {})
            if diagnostics is not None:
                notes["_diagnostics"] = diagnostics
                if attempt is not None:
                    attempts_map = dict(notes.get("_diagnostics_attempts") or {})
                    attempts_map[str(attempt)] = diagnostics
                    notes["_diagnostics_attempts"] = attempts_map
            if cleaned_at is not None:
                cleaned_iso = cleaned_at.isoformat()
                if isinstance(notes.get("_diagnostics"), Mapping):
                    top_meta = notes["_diagnostics"]
                    if (
                        attempt is None
                        or not top_meta.get("attempt")
                        or int(top_meta.get("attempt") or 0) == attempt
                    ):
                        notes["_diagnostics"] = {
                            **top_meta,
                            "cleaned_at": cleaned_iso,
                        }
                if attempt is not None:
                    attempts_map = dict(notes.get("_diagnostics_attempts") or {})
                    existing_attempt = attempts_map.get(str(attempt))
                    if isinstance(existing_attempt, Mapping):
                        attempts_map[str(attempt)] = {
                            **existing_attempt,
                            "cleaned_at": cleaned_iso,
                        }
                        notes["_diagnostics_attempts"] = attempts_map
            if sandbox_command_id is not None:
                notes["_sandbox_command_id"] = sandbox_command_id
            AgentFixRun.no_workspace_objects.filter(id=locked.id).update(
                engine_notes=notes, updated_at=timezone.now()
            )
    except Exception:  # noqa: BLE001 - diagnostics persistence is fail-open
        logger.warning(
            "agent_fix_diagnostics_notes_not_saved",
            fix_run=str(fix_run_id),
            exc_info=True,
        )


def _existing_attempt_diagnostics(
    fix_run: AgentFixRun, attempt_num: int
) -> Mapping[str, Any]:
    notes = fix_run.engine_notes if isinstance(fix_run.engine_notes, Mapping) else {}
    attempts_map = notes.get("_diagnostics_attempts")
    if isinstance(attempts_map, Mapping):
        existing = attempts_map.get(str(attempt_num))
        if isinstance(existing, Mapping):
            return existing
    top_meta = notes.get("_diagnostics")
    if isinstance(top_meta, Mapping):
        recorded_attempt = top_meta.get("attempt")
        if recorded_attempt is None or int(recorded_attempt or 0) == attempt_num:
            return top_meta
    return {}


def _should_capture_running_diagnostics(fix_run: AgentFixRun, now: datetime) -> bool:
    """Throttle periodic ``Observation.RUNNING`` S3 captures to once per minute
    unless stage, state, or attempt changed since the last capture."""
    attempt_num = max(1, int(fix_run.sandbox_attempt or 1))
    existing = _existing_attempt_diagnostics(fix_run, attempt_num)
    if not existing:
        return True
    recorded_attempt = existing.get("attempt")
    if recorded_attempt is not None and int(recorded_attempt) != attempt_num:
        return True
    if "stage" in existing and str(existing.get("stage") or "") != str(
        fix_run.stage or ""
    ):
        return True
    if "state" in existing and str(existing.get("state") or "") != str(
        fix_run.state or ""
    ):
        return True
    raw_captured = existing.get("captured_at")
    if not isinstance(raw_captured, str) or not raw_captured.strip():
        return True
    try:
        captured_at = parse_datetime(raw_captured.strip())
    except (ValueError, TypeError):
        captured_at = None
    if captured_at is None:
        return True
    if timezone.is_naive(captured_at):
        captured_at = timezone.make_aware(captured_at, UTC)
    return (now - captured_at) >= timedelta(
        seconds=_RUNNING_DIAGNOSTICS_INTERVAL_SECONDS
    )


def _capture_fix_diagnostics(
    fix_run: AgentFixRun,
    sandbox: Any,
    *,
    command_id: str | None,
    attempt: int | None = None,
    exit_code: int | None = None,
    command_status: str | None = None,
    cleaned_at: datetime | None = None,
    log_output: str | None = None,
) -> dict[str, Any] | None:
    """Best-effort, fail-open capture of Epoch engine logs to object storage."""
    if log_output is None:
        if not command_id:
            return None
        try:
            logs = sandbox.process.get_session_command_logs(
                ENGINE_SESSION, command_id, request_timeout=_PROVIDER_TIMEOUT_SECONDS
            )
            log_output = getattr(logs, "output", None)
            if log_output is None:
                log_output = "\n".join(
                    part
                    for part in (
                        getattr(logs, "stdout", ""),
                        getattr(logs, "stderr", ""),
                    )
                    if part
                )
        except Exception:  # noqa: BLE001 - sandbox may already be gone
            return None
    if log_output is None:
        return None
    attempt_num = max(
        1, int(attempt if attempt is not None else (fix_run.sandbox_attempt or 1))
    )
    existing_meta = _existing_attempt_diagnostics(fix_run, attempt_num)
    effective_exit_code = (
        exit_code if exit_code is not None else existing_meta.get("exit_code")
    )
    effective_command_status = (
        command_status
        if command_status is not None
        else existing_meta.get("command_status")
    )
    effective_finished_at = (
        fix_run.finished_at
        or existing_meta.get("finished_at")
        or (timezone.now() if effective_exit_code is not None else None)
    )
    effective_cleaned_at = (
        cleaned_at if cleaned_at is not None else existing_meta.get("cleaned_at")
    )
    secret_values = (
        cached_attempt_redaction_values(_redaction_cache_key(fix_run.id, attempt_num))
        or ()
    )
    meta = persist_ephemeral_diagnostics(
        scope="epoch",
        organization_id=fix_run.organization_id,
        resource_id=f"{fix_run.id}/attempt-{attempt_num}",
        sandbox_id=str(fix_run.sandbox_ref or getattr(sandbox, "id", "")),
        entrypoint_log=str(log_output),
        exit_code=effective_exit_code,
        command_status=effective_command_status,
        started_at=fix_run.started_at,
        finished_at=effective_finished_at,
        cleaned_at=effective_cleaned_at,
        secret_values=secret_values,
    )
    if meta is not None:
        meta_with_attempt = {
            **meta,
            "attempt": attempt_num,
            "stage": str(fix_run.stage or ""),
            "state": str(fix_run.state or ""),
        }
        _save_fix_engine_notes(
            fix_run.id, diagnostics=meta_with_attempt, attempt=attempt_num
        )
        return meta_with_attempt
    return None


def rotate_credentials(
    fix_run_id: str, *, segment: int | None = None
) -> EngineCredentials | None:
    """A new token for the sandbox about to run the engine; the previous sandbox's stops
    working. None when the run is no longer running."""
    token = f"fagi_ep_{secrets.token_urlsafe(32)}"
    with transaction.atomic():
        fix_run = AgentFixRun.no_workspace_objects.select_for_update().get(
            id=fix_run_id
        )
        if fix_run.state != AgentFixRun.State.RUNNING or (
            segment is not None and resume_segment(fix_run) != segment
        ):
            return None
        fix_run.token_hash = hash_secret(token)
        fix_run.token_expires_at = _credentials_expiry(fix_run)
        # A new engine has the report timeout to send its first report.
        fix_run.heartbeat_at = timezone.now()
        fix_run.save(
            update_fields=[
                "token_hash",
                "token_expires_at",
                "heartbeat_at",
                "updated_at",
            ]
        )
    return EngineCredentials(token=token, expires_at=fix_run.token_expires_at)


def observe(
    fix_run_id: str, command_id: str, *, segment: int | None = None
) -> Observation:
    """One look at a running fix. Raises only what a later look can outlive; any other
    error ends the run as failed, since looking again would hit it again."""
    try:
        return _look(fix_run_id, command_id, segment=segment)
    except Exception as exc:
        if isinstance(exc, _TRANSIENT_WATCH_ERRORS) and not isinstance(
            exc, SandboxProviderConfigurationError
        ):
            raise
        logger.exception("agent_fix_watch_failed", fix_run=str(fix_run_id))
        close_fix_run(
            fix_run_id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_watch_failed",
                "message": "the platform could not watch the engine",
            },
            expected_segment=segment,
        )
        return Observation.ENDED


def _look(
    fix_run_id: str, command_id: str, *, segment: int | None = None
) -> Observation:
    """The run's state, deadline and last report are read before the sandbox, so a
    sandbox API outage cannot hide a late run or a dead engine. Renews the sandbox's
    lease while the engine runs."""
    fix_run = AgentFixRun.no_workspace_objects.get(id=fix_run_id)
    if segment is not None and resume_segment(fix_run) != segment:
        logger.info(
            "agent_fix_watch_stale_segment",
            fix_run=str(fix_run.id),
            expected_segment=segment,
            current_segment=resume_segment(fix_run),
        )
        return Observation.ENDED
    settled = _settled(fix_run)
    if settled is not None:
        return settled
    if stop_if_budget_exhausted(fix_run, expected_segment=segment):
        return Observation.ENDED
    now = timezone.now()
    if now >= fix_deadline(fix_run):
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.OUT_OF_TIME,
            failure={
                "code": "fix_deadline",
                "message": "the epoch ran out of the time it was given",
            },
            expected_segment=segment,
        )
        return Observation.ENDED
    if fix_run.heartbeat_at is None:
        return Observation.ENGINE_GONE
    silent_for = now - fix_run.heartbeat_at
    if silent_for > timedelta(seconds=settings.AGENT_FIX_HEARTBEAT_TIMEOUT_SECONDS):
        if fix_run.sandbox_ref:
            try:
                silent_sandbox = _provider().get(
                    fix_run.sandbox_ref, request_timeout=_PROVIDER_TIMEOUT_SECONDS
                )
                _capture_fix_diagnostics(
                    fix_run,
                    silent_sandbox,
                    command_id=command_id,
                    command_status="heartbeat_timeout",
                )
            except Exception:  # noqa: BLE001 - best-effort capture on timeout
                logger.warning(
                    "agent_fix_diagnostics_capture_failed",
                    fix_run=str(fix_run.id),
                    phase="heartbeat_timeout",
                    exc_info=True,
                )
        logger.warning(
            "agent_fix_engine_silent",
            fix_run=str(fix_run.id),
            silent_seconds=int(silent_for.total_seconds()),
        )
        return Observation.ENGINE_GONE
    provider = _provider()
    try:
        sandbox = provider.get(
            fix_run.sandbox_ref, request_timeout=_PROVIDER_TIMEOUT_SECONDS
        )
    except SandboxNotFoundError:
        logger.warning("agent_fix_sandbox_gone", fix_run=str(fix_run.id))
        return Observation.ENGINE_GONE
    command = sandbox.process.get_session_command(
        ENGINE_SESSION, command_id, request_timeout=_PROVIDER_TIMEOUT_SECONDS
    )
    if command.exit_code is not None:
        logs = sandbox.process.get_session_command_logs(
            ENGINE_SESSION, command_id, request_timeout=_PROVIDER_TIMEOUT_SECONDS
        )
        raw_output = str(getattr(logs, "output", "") or "")
        try:
            _capture_fix_diagnostics(
                fix_run,
                sandbox,
                command_id=command_id,
                exit_code=command.exit_code,
                command_status="exited",
                log_output=raw_output,
            )
        except Exception:  # noqa: BLE001 - diagnostics must never fail Epoch observe()
            logger.warning(
                "agent_fix_diagnostics_capture_failed",
                fix_run=str(fix_run.id),
                phase="exited",
                exc_info=True,
            )
        attempt_num = max(1, int(fix_run.sandbox_attempt or 1))
        cache_key = _redaction_cache_key(fix_run.id, attempt_num)
        secret_values = cached_attempt_redaction_values(cache_key) or ()
        redacted_output = redact_log_text(raw_output, secret_values)
        logger.warning(
            "agent_fix_engine_exited",
            fix_run=str(fix_run.id),
            exit_code=command.exit_code,
            # The sandbox is released next, and this is the only record of why it ended.
            output=redacted_output[-_EXIT_OUTPUT_CHARS:],
        )
        return Observation.ENGINE_GONE
    if _should_capture_running_diagnostics(fix_run, now):
        try:
            _capture_fix_diagnostics(
                fix_run,
                sandbox,
                command_id=command_id,
                command_status="running",
            )
        except Exception:  # noqa: BLE001 - diagnostics must never fail Epoch observe()
            logger.warning(
                "agent_fix_diagnostics_capture_failed",
                fix_run=str(fix_run.id),
                phase="running",
                exc_info=True,
            )
    provider.renew_ttl(sandbox, LEASE_SECONDS)
    renew_slot_lease(fix_run.sandbox_ref, LEASE_SECONDS)
    return Observation.RUNNING


def release(
    fix_run_id: str,
    *,
    segment: int | None = None,
    release_acquiring: bool = False,
) -> None:
    """Delete the fix's sandbox, if it has one. Safe to repeat."""
    fix_run = AgentFixRun.no_workspace_objects.filter(id=fix_run_id).first()
    if (
        fix_run is not None
        and segment is not None
        and resume_segment(fix_run) != segment
    ):
        logger.info(
            "agent_fix_release_stale_segment",
            fix_run=str(fix_run.id),
            expected_segment=segment,
            current_segment=resume_segment(fix_run),
        )
        return
    attempt_num = (
        max(1, int(fix_run.sandbox_attempt or 1)) if fix_run is not None else 1
    )
    sandbox_ref = fix_run.sandbox_ref if fix_run is not None else ""
    try:
        if sandbox_ref:
            provider = _provider()
            sandbox = None
            absent = False
            try:
                sandbox = provider.get(
                    sandbox_ref, request_timeout=_PROVIDER_TIMEOUT_SECONDS
                )
            except SandboxNotFoundError:
                sandbox = None
                absent = True
            if sandbox is not None:
                command_id = (
                    (fix_run.engine_notes or {}).get("_sandbox_command_id")
                    if fix_run is not None
                    else None
                )
                if fix_run is not None and command_id:
                    try:
                        _capture_fix_diagnostics(
                            fix_run,
                            sandbox,
                            command_id=command_id,
                            attempt=attempt_num,
                        )
                    except Exception:  # noqa: BLE001 - never block sandbox deletion
                        logger.warning(
                            "agent_fix_diagnostics_capture_failed",
                            fix_run=str(fix_run.id),
                            phase="release",
                            exc_info=True,
                        )
                try:
                    absent = (
                        provider.delete(sandbox, timeout=120, wait=True) is not False
                    )
                except SandboxNotFoundError:
                    absent = True
                if fix_run is not None and absent:
                    _save_fix_engine_notes(
                        fix_run.id, attempt=attempt_num, cleaned_at=timezone.now()
                    )
            if absent:
                release_slot_by_provider_ref(sandbox_ref, reason="deleted")
                AgentFixRun.no_workspace_objects.filter(
                    id=fix_run_id, sandbox_ref=sandbox_ref
                ).update(sandbox_ref="", updated_at=timezone.now())
                logger.info(
                    "agent_fix_sandbox_released",
                    fix_run=str(fix_run_id),
                    sandbox=sandbox_ref,
                )
        if release_acquiring:
            release_acquiring_slot(
                SandboxSlot.Kind.AGENT_FIX, str(fix_run_id), reason="workflow_release"
            )
    finally:
        forget_attempt_redaction_values(_redaction_cache_key(fix_run_id, attempt_num))
        forget_attempt_redaction_values(
            _redaction_cache_key(fix_run_id, attempt_num + 1)
        )


def _start_engine(sandbox, capability: EngineCapability) -> str:
    """Write the capability file, readable by the engine's user alone, and start the
    engine on it. Returns the engine's command id."""
    sandbox.fs.upload_file(capability.model_dump_json().encode(), CAPABILITY_PATH)
    prepared = sandbox.process.exec(f"chmod 0600 {CAPABILITY_PATH}", timeout=30)
    if prepared.exit_code:
        raise HostedHarnessError(
            "fix_sandbox_prepare_failed", prepared.result[-500:], status_code=502
        )
    sandbox.process.create_session(ENGINE_SESSION)
    # Only the template's PATH (node lives under /opt): every process in the sandbox
    # sees the environment, so credentials stay in the capability file.
    engine_env = {"PATH": _CHAT_RUNTIME_PATH}
    pack_mode = settings.AGENT_FIX_PACK_REPEATS.strip().lower()
    if pack_mode:
        if pack_mode in settings.AGENT_FIX_PACK_REPEATS_MODES:
            engine_env["OMEGA_PACK_REPEATS"] = pack_mode
        else:
            logger.warning("agent_fix_invalid_pack_repeats_mode", mode=pack_mode)
    command = sandbox.process.execute_session_command(
        ENGINE_SESSION,
        SandboxCommandRequest(
            command=settings.AGENT_FIX_ENGINE_COMMAND,
            env=engine_env,
            run_async=True,
        ),
    )
    return str(command.cmd_id)


def _acquire_admission_lock() -> None:
    """Acquire the global admission advisory lock before any AgentFixRun row locks."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            ["simulate.agent_fix.admission"],
        )


def _send_admit_signals(targets: Sequence[tuple[UUID, int]]) -> None:
    for fix_run_id, segment in targets:
        try:
            if segment > 0:
                signal_agent_fix_admitted(str(fix_run_id), segment=segment)
            else:
                signal_agent_fix_admitted(str(fix_run_id))
        except Exception:  # noqa: BLE001 - wake signal is fail-open; fallback timer / sweep recovers
            logger.warning(
                "agent_fix_admit_signal_failed",
                fix_run=str(fix_run_id),
                exc_info=True,
            )


_ADMISSION_QUEUE_SCAN_MULTIPLIER = 8
_ADMISSION_QUEUE_SCAN_FLOOR = 64


def _admission_queue_scan_limit(free_global: int) -> int:
    """Deterministic upper bound on queued rows scanned under the global admission lock."""
    return max(
        max(0, int(free_global)) * _ADMISSION_QUEUE_SCAN_MULTIPLIER,
        _ADMISSION_QUEUE_SCAN_FLOOR,
    )


def _prefetch_queued_org_caps(scan_limit: int) -> dict[UUID, int]:
    """Resolve per-org concurrency caps for oldest queued runs outside the admission lock."""
    queued_org_ids = set(
        AgentFixRun.no_workspace_objects.filter(
            ENGINE_SLOT_Q,
            deleted=False,
            state=AgentFixRun.State.QUEUED,
        )
        .order_by("created_at", "id")
        .values_list("organization_id", flat=True)[:scan_limit]
    )
    return {org_id: effective_org_max_running(org_id) for org_id in queued_org_ids}


def _promote_queued_locked(
    *,
    skip_signal_ids: Collection[UUID] = (),
    skip_signal_segment: int | None = None,
    prefetched_org_caps: Mapping[UUID, int] | None = None,
) -> list[UUID]:
    """Promote queued engine runs in fair-share order under the admission advisory lock."""
    running_by_org: dict[UUID, int] = dict(
        AgentFixRun.no_workspace_objects.filter(
            ENGINE_SLOT_Q,
            deleted=False,
            state__in=(AgentFixRun.State.RUNNING, AgentFixRun.State.STOPPING),
        )
        .order_by()
        .values("organization_id")
        .annotate(n=Count("id"))
        .values_list("organization_id", "n")
    )
    free_global = settings.AGENT_FIX_MAX_RUNNING - sum(running_by_org.values())
    if free_global <= 0:
        return []

    scan_limit = _admission_queue_scan_limit(free_global)
    queued_rows = list(
        AgentFixRun.no_workspace_objects.filter(
            ENGINE_SLOT_Q,
            deleted=False,
            state=AgentFixRun.State.QUEUED,
        )
        .order_by("created_at", "id")
        .values_list("id", "organization_id", "created_at")[:scan_limit]
    )
    if not queued_rows:
        return []

    cached_caps = prefetched_org_caps or {}
    org_caps = {
        org_id: (
            cached_caps[org_id]
            if org_id in cached_caps
            else effective_org_max_running(org_id)
        )
        for org_id in {row[1] for row in queued_rows}
    }
    picked_ids, _remaining = fair_share_pick(
        running_by_org, queued_rows, org_caps, limit=free_global
    )
    if not picked_ids:
        return []

    now = timezone.now()
    promoted_targets: list[tuple[UUID, int]] = []
    promoted_orgs: set[UUID] = set()
    skip_set = set(skip_signal_ids)
    # Lock promoted rows in deterministic ID order after acquiring the advisory lock.
    locked_rows = list(
        AgentFixRun.no_workspace_objects.select_for_update()
        .filter(id__in=picked_ids)
        .order_by("id")
    )
    for row in locked_rows:
        if row.state != AgentFixRun.State.QUEUED:
            continue
        row.state = AgentFixRun.State.RUNNING
        if row.started_at is None:
            row.started_at = now
        row.token_hash = ""
        notes = dict(row.engine_notes or {})
        notes_changed = False
        seg = resume_segment(notes)
        if notes.get("segment_max_minutes") is not None or seg > 0:
            notes["segment_started_at"] = now.isoformat()
            notes_changed = True
        if row.engine_notes:
            # A launch forgets older losses, so a model it loses again is noted anew.
            notes["lost_models"] = recent_lost_models(row.engine_notes)
            notes_changed = True
        if notes_changed:
            row.engine_notes = notes
        row.save(
            update_fields=[
                "state",
                "started_at",
                "token_hash",
                "engine_notes",
                "updated_at",
            ]
        )
        schedule_epoch_update(row, event="state_changed")
        promoted_orgs.add(row.organization_id)
        promoted_targets.append((row.id, seg))

    for org_id in promoted_orgs:
        schedule_org_queue_changed(org_id)

    to_signal = tuple(
        (fix_id, seg)
        for fix_id, seg in promoted_targets
        if fix_id not in skip_set
        or (skip_signal_segment is not None and seg != skip_signal_segment)
    )
    if to_signal:
        transaction.on_commit(partial(_send_admit_signals, to_signal))
    return [fix_id for fix_id, _seg in promoted_targets]


def promote_queued_fix_runs() -> list[UUID]:
    """Promote queued engine runs in fair-share order across organizations."""
    prefetched_org_caps = _prefetch_queued_org_caps(
        _admission_queue_scan_limit(settings.AGENT_FIX_MAX_RUNNING)
    )
    with transaction.atomic():
        _acquire_admission_lock()
        return _promote_queued_locked(prefetched_org_caps=prefetched_org_caps)


def claim(fix_run_id: str, *, segment: int | None = None) -> Observation | None:
    """Take the run's next step (a sandbox, or its first step writing variations), or say
    why it gets none. The previous sandbox's credentials stop working here, before anything
    new exists. A fix held back by the caps stays queued, and its deadline has not started."""
    refusal, _claimed_now = _claim(fix_run_id, segment=segment)
    return refusal


def _claim(
    fix_run_id: str, *, segment: int | None = None
) -> tuple[Observation | None, bool]:
    initial = (
        AgentFixRun.no_workspace_objects.filter(id=fix_run_id)
        .values_list("id", "state", "engine_notes")
        .first()
    )
    if initial is None:
        raise AgentFixRun.DoesNotExist(
            f"AgentFixRun matching query does not exist: {fix_run_id}"
        )
    target_id, initial_state, initial_notes = initial
    if segment is not None and resume_segment(initial_notes) != segment:
        logger.info(
            "agent_fix_claim_stale_segment",
            fix_run=str(target_id),
            expected_segment=segment,
            current_segment=resume_segment(initial_notes),
        )
        return Observation.ENDED, False
    needs_admission = initial_state == AgentFixRun.State.QUEUED
    prefetched_org_caps = (
        _prefetch_queued_org_caps(
            _admission_queue_scan_limit(settings.AGENT_FIX_MAX_RUNNING)
        )
        if needs_admission
        else None
    )
    claimed_now = False
    with transaction.atomic():
        promoted_ids: set[UUID] = set()
        if needs_admission:
            # Lock order: global admission advisory lock first, row locks second.
            _acquire_admission_lock()
            promoted_ids = set(
                _promote_queued_locked(
                    skip_signal_ids={target_id},
                    skip_signal_segment=segment,
                    prefetched_org_caps=prefetched_org_caps,
                )
            )
            claimed_now = target_id in promoted_ids
        fix_run = AgentFixRun.no_workspace_objects.select_for_update().get(id=target_id)
        if segment is not None and resume_segment(fix_run) != segment:
            logger.info(
                "agent_fix_claim_stale_segment",
                fix_run=str(fix_run.id),
                expected_segment=segment,
                current_segment=resume_segment(fix_run),
            )
            return Observation.ENDED, False
        settled = _settled(fix_run)
        if settled is not None:
            return settled, False
        held_back = fix_run.state == AgentFixRun.State.QUEUED
        if not held_back and fix_run.id not in promoted_ids:
            fix_run.token_hash = ""
            if fix_run.engine_notes:
                # A launch forgets older losses, so a model it loses again is noted anew.
                fix_run.engine_notes = {
                    **fix_run.engine_notes,
                    "lost_models": recent_lost_models(fix_run.engine_notes),
                }
            fix_run.save(
                update_fields=[
                    "token_hash",
                    "engine_notes",
                    "updated_at",
                ]
            )
    if stop_if_budget_exhausted(fix_run, expected_segment=segment):
        return Observation.ENDED, False
    attempts = settings.AGENT_FIX_MAX_SANDBOX_ATTEMPTS
    segment_base = int((fix_run.engine_notes or {}).get("sandbox_attempt_base") or 0)
    segment_attempts = max(0, int(fix_run.sandbox_attempt or 0) - segment_base)
    end_state = AgentFixRun.State.FAILED
    if held_back:
        q_deadline = queue_deadline(fix_run)
        if q_deadline is None or timezone.now() < q_deadline:
            return Observation.WAITING, False
        failure = {
            "code": "fix_queue_timeout",
            "message": "too many epochs are running; try again later",
        }
    elif timezone.now() >= fix_deadline(fix_run):
        end_state = AgentFixRun.State.OUT_OF_TIME
        failure = {
            "code": "fix_deadline",
            "message": "the epoch ran out of the time it was given",
        }
    elif segment_attempts >= attempts:
        message = f"the engine stopped {attempts} times before it finished"
        if last_error := (fix_run.engine_notes or {}).get("last_error"):
            message = f"{message}; last error: {last_error}"
        failure = {"code": "fix_engine_died", "message": message}
    else:
        return None, claimed_now
    close_fix_run(fix_run.id, end_state, failure=failure, expected_segment=segment)
    return Observation.ENDED, False


def _settled(fix_run: AgentFixRun) -> Observation | None:
    """ENDED or STOPPING when the run no longer needs an engine."""
    if fix_run.state == AgentFixRun.State.STOPPING:
        return Observation.STOPPING
    if fix_run.state not in AgentFixRun.ACTIVE_STATES:
        return Observation.ENDED
    return None


def _credentials_expiry(fix_run: AgentFixRun) -> datetime:
    """The engine's token outlives the deadline by a grace period, so a
    final report sent near the deadline still lands. The workflow ends the run itself
    at the deadline."""
    grace = timedelta(seconds=settings.AGENT_FIX_TOKEN_GRACE_SECONDS)
    return fix_deadline(fix_run) + grace


def _provider() -> SandboxRuntimeProvider:
    provider = get_sandbox_provider()
    if provider.name != "e2b":
        raise HostedHarnessError(
            "fix_sandbox_unavailable",
            "Epoch runs in an E2B sandbox; set HOSTED_SANDBOX_PROVIDER=e2b",
            status_code=503,
        )
    return provider


def _launch_spec(
    fix_run: AgentFixRun, provider: SandboxRuntimeProvider
) -> SandboxLaunchSpec:
    template = settings.AGENT_FIX_E2B_TEMPLATE_REFERENCE
    if not template:
        raise HostedHarnessError(
            "fix_sandbox_unavailable",
            "AGENT_FIX_E2B_TEMPLATE_REFERENCE is not set",
            status_code=503,
        )
    # The engine reaches only its fix's API on the platform, models included.
    domains = {_hostname_from_url(_public_base_url())}
    _validate_resolved_egress_domains(domains, max_domains=provider.max_egress_domains)
    # E2B sizes a sandbox by its template; this only passes the provider's admission.
    cpu_units, memory_mb, disk_gb = E2BSandboxRuntimeProvider.configured_resources()
    return SandboxLaunchSpec(
        cpu_units=cpu_units,
        memory_mb=memory_mb,
        disk_gb=disk_gb,
        ttl_seconds=LEASE_SECONDS,
        os_user=settings.ALK_HOSTED_SANDBOX_OS_USER,
        labels={"futureagi.fix_run": str(fix_run.id)},
        allowed_domains=tuple(sorted(domains)),
        runtime_name=template,
    )


def _public_base_url() -> str:
    return public_base_url(error_status=503)
