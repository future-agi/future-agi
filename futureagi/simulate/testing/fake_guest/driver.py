from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass
from enum import StrEnum

from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, transaction

from simulate.models import HostedHarnessJob
from simulate.services.hosted_harness import NothingToLaunch, launched_attempt
from simulate.testing.fake_guest.constants import (
    ALLOWED_FAKE_GUEST_ENV_TYPES,
    GuestDriver,
)
from simulate.testing.fake_guest.replayer import ReplayReport, replay_fake_guest

logger = logging.getLogger(__name__)


@dataclass
class _ActiveFakeGuestRun:
    run_token: str
    workflow_id: str
    cancel_event: threading.Event
    done_event: threading.Event
    thread: threading.Thread | None = None


_ACTIVE_RUNS_LOCK = threading.Lock()
_ACTIVE_RUNS: dict[str, _ActiveFakeGuestRun] = {}


class FakeGuestDriverForbiddenError(RuntimeError):
    """Raised when HARNESS_GUEST_DRIVER=fake is configured outside test/e2e settings."""


def configured_guest_driver() -> GuestDriver:
    raw = (
        str(getattr(settings, "HARNESS_GUEST_DRIVER", GuestDriver.SANDBOX) or "")
        .strip()
        .lower()
    )
    if not raw:
        return GuestDriver.SANDBOX
    try:
        return GuestDriver(raw)
    except ValueError as exc:
        raise ValueError(
            f"Unsupported HARNESS_GUEST_DRIVER={raw!r}; expected 'sandbox' or 'fake'"
        ) from exc


def ensure_fake_guest_allowed(*, require_explicit_test_flag: bool = True) -> None:
    """Fail closed unless running inside test or explicitly-enabled local E2E settings."""
    env_type = str(getattr(settings, "ENV_TYPE", "") or "").strip().lower()
    if env_type not in ALLOWED_FAKE_GUEST_ENV_TYPES:
        raise FakeGuestDriverForbiddenError(
            f"Fake harness guest is forbidden for ENV_TYPE={env_type!r}; "
            "permitted only in local/test environments"
        )
    if not require_explicit_test_flag:
        return
    in_test_settings = bool(getattr(settings, "TESTING", False)) or bool(
        getattr(settings, "TEST", False)
    )
    explicitly_allowed = bool(getattr(settings, "ALLOW_FAKE_HARNESS_GUEST", False))
    if not (in_test_settings or explicitly_allowed):
        raise FakeGuestDriverForbiddenError(
            "HARNESS_GUEST_DRIVER=fake requires TESTING=True, TEST=True, or "
            "ALLOW_FAKE_HARNESS_GUEST=True"
        )


def is_fake_guest_allowed(*, require_explicit_test_flag: bool = True) -> bool:
    """Return whether the fake harness guest is permitted in the active environment."""
    try:
        ensure_fake_guest_allowed(require_explicit_test_flag=require_explicit_test_flag)
    except FakeGuestDriverForbiddenError:
        return False
    return True


def is_fake_guest_driver_active() -> bool:
    if configured_guest_driver() != GuestDriver.FAKE:
        return False
    ensure_fake_guest_allowed(require_explicit_test_flag=True)
    return True


class FakeGuestDispatchFault(StrEnum):
    REFUSE = "refuse"
    TIMEOUT = "timeout"


def _merged_job_metadata(job: HostedHarnessJob) -> dict[str, object]:
    merged: dict[str, object] = {}
    if job.environment_id is not None:
        parent_payload = (
            HostedHarnessJob.no_workspace_objects.filter(id=job.environment_id)
            .values_list("payload", flat=True)
            .first()
        )
        if isinstance(parent_payload, dict) and isinstance(
            parent_payload.get("metadata"), dict
        ):
            merged.update(parent_payload["metadata"])
    if isinstance(job.payload, dict) and isinstance(job.payload.get("metadata"), dict):
        merged.update(job.payload["metadata"])
    return merged


def _resolve_script_for_job(job: HostedHarnessJob) -> str:
    metadata = _merged_job_metadata(job)
    override = metadata.get("fake_guest_script")
    if isinstance(override, str) and override.strip():
        return override.strip()
    return str(
        getattr(settings, "HARNESS_FAKE_GUEST_SCRIPT", "voice_vapi_happy")
        or "voice_vapi_happy"
    ).strip()


def _resolve_speed_for_job(job: HostedHarnessJob) -> float:
    metadata = _merged_job_metadata(job)
    override = metadata.get("fake_guest_speed")
    if isinstance(override, (int, float)) and not isinstance(override, bool):
        return float(override)
    raw = getattr(settings, "HARNESS_FAKE_GUEST_SPEED", 0.0)
    return float(raw or 0.0)


def _resolve_float_metadata(
    job: HostedHarnessJob, key: str, default: float = 0.0
) -> float:
    metadata = _merged_job_metadata(job)
    override = metadata.get(key)
    if isinstance(override, (int, float)) and not isinstance(override, bool):
        return max(0.0, float(override))
    return default


FAKE_GUEST_LISTEN_URL_CACHE_KEY_PREFIX = "live_view:fake_guest_listen_url:"
FAKE_GUEST_LISTEN_URL_TTL_SECONDS = 3600


def fake_guest_listen_url_cache_key(job_id: str | uuid.UUID) -> str:
    return f"{FAKE_GUEST_LISTEN_URL_CACHE_KEY_PREFIX}{job_id}"


def set_fake_guest_listen_url_override(
    job_id: str | uuid.UUID,
    listen_url: str | None,
    *,
    ttl_seconds: int = FAKE_GUEST_LISTEN_URL_TTL_SECONDS,
) -> None:
    ensure_fake_guest_allowed(require_explicit_test_flag=True)
    cache_key = fake_guest_listen_url_cache_key(job_id)
    cleaned = listen_url.strip() if isinstance(listen_url, str) else ""
    if not cleaned:
        cache.delete(cache_key)
        return
    cache.set(cache_key, cleaned, timeout=ttl_seconds)


def _resolve_listen_url_override(job: HostedHarnessJob) -> str | None:
    candidate_ids: list[uuid.UUID] = [job.id]
    if job.environment_id is not None and job.environment_id != job.id:
        candidate_ids.append(job.environment_id)
    for candidate_id in candidate_ids:
        cached_value = cache.get(fake_guest_listen_url_cache_key(candidate_id))
        if isinstance(cached_value, str) and cached_value.strip():
            return cached_value.strip()
    return None


def _resolve_optional_int_metadata(job: HostedHarnessJob, key: str) -> int | None:
    metadata = _merged_job_metadata(job)
    raw = metadata.get(key)
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, (float, str)):
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def _resolve_bool_metadata(job: HostedHarnessJob, key: str) -> bool:
    metadata = _merged_job_metadata(job)
    return bool(metadata.get(key))


def _pop_dispatch_fault(job: HostedHarnessJob) -> FakeGuestDispatchFault | None:
    target_id = job.environment_id or job.id
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=target_id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        raw_faults = metadata.get("fake_guest_dispatch_faults")
        if not isinstance(raw_faults, list) or not raw_faults:
            return None
        next_raw = str(raw_faults[0]).strip().lower()
        remaining = list(raw_faults[1:])
        metadata["fake_guest_dispatch_faults"] = remaining
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
    try:
        return FakeGuestDispatchFault(next_raw)
    except ValueError as exc:
        raise ValueError(f"Unsupported fake_guest_dispatch_fault={next_raw!r}") from exc


def _release_active_run(job_key: str, run_token: str) -> None:
    with _ACTIVE_RUNS_LOCK:
        current = _ACTIVE_RUNS.get(job_key)
        if current is not None and current.run_token == run_token:
            _ACTIVE_RUNS.pop(job_key, None)
            current.done_event.set()


def dispatch_fake_guest_workflow(
    job_id: str,
    *,
    endpoint_base_url: str,
    allow_completed_replay: bool = True,
) -> str:
    """Start the fake guest instead of Temporal when HARNESS_GUEST_DRIVER=fake."""
    ensure_fake_guest_allowed(require_explicit_test_flag=True)
    job_key = str(job_id)
    workflow_id = f"fake-guest-{job_key}"
    active_run = _ActiveFakeGuestRun(
        run_token=uuid.uuid4().hex,
        workflow_id=workflow_id,
        cancel_event=threading.Event(),
        done_event=threading.Event(),
    )

    with _ACTIVE_RUNS_LOCK:
        existing = _ACTIVE_RUNS.get(job_key)
        if existing is not None:
            return existing.workflow_id
        _ACTIVE_RUNS[job_key] = active_run

    started_background = False
    try:
        job = HostedHarnessJob.no_workspace_objects.get(id=job_id)
        if (not allow_completed_replay and job.current_attempt_number > 0) or (
            launched_attempt(job.id) is not None
        ):
            return workflow_id

        dispatch_fault = _pop_dispatch_fault(job)
        if dispatch_fault == FakeGuestDispatchFault.REFUSE:
            raise ConnectionRefusedError("fake_guest_dispatch_refused")

        script_name = _resolve_script_for_job(job)
        speed = _resolve_speed_for_job(job)
        pre_terminal_delay_s = _resolve_float_metadata(
            job, "fake_guest_pre_terminal_delay_s"
        )
        post_cancel_delay_s = _resolve_float_metadata(
            job, "fake_guest_post_cancel_delay_s"
        )
        listen_url_override = _resolve_listen_url_override(job)
        trial_active_delay_s = _resolve_float_metadata(
            job, "fake_guest_trial_active_delay_s"
        )
        trial_active_delay_ref = _resolve_optional_int_metadata(
            job, "fake_guest_trial_active_delay_ref"
        )
        trial_grading_delay_s = _resolve_float_metadata(
            job, "fake_guest_trial_grading_delay_s"
        )
        trial_grading_delay_ref = _resolve_optional_int_metadata(
            job, "fake_guest_trial_grading_delay_ref"
        )
        emit_usage_report = _resolve_bool_metadata(job, "fake_guest_emit_usage_report")
        base_url = (
            str(getattr(settings, "HARNESS_FAKE_GUEST_BASE_URL", "") or "").strip()
            or None
        )
        run_sync = bool(
            getattr(
                settings,
                "HARNESS_FAKE_GUEST_SYNC",
                base_url is None
                and (
                    getattr(settings, "TESTING", False)
                    or getattr(settings, "TEST", False)
                ),
            )
        )

        if run_sync:
            try:
                replay_fake_guest(
                    job,
                    script_name,
                    base_url=base_url,
                    endpoint_base_url=endpoint_base_url,
                    speed=speed,
                    cancel_event=active_run.cancel_event,
                    cancel_wait_timeout_s=0.0,
                    resume_launched=True,
                    pre_terminal_delay_s=pre_terminal_delay_s,
                    post_cancel_delay_s=post_cancel_delay_s,
                    listen_url_override=listen_url_override,
                    trial_active_delay_s=trial_active_delay_s,
                    trial_active_delay_ref=trial_active_delay_ref,
                    trial_grading_delay_s=trial_grading_delay_s,
                    trial_grading_delay_ref=trial_grading_delay_ref,
                    emit_usage_report=emit_usage_report,
                )
            except NothingToLaunch:
                logger.info(
                    "fake_guest_nothing_to_launch job_id=%s script=%s",
                    job_key,
                    script_name,
                )
            if dispatch_fault == FakeGuestDispatchFault.TIMEOUT:
                raise TimeoutError("fake_guest_dispatch_unconfirmed")
            return workflow_id

        cancel_wait_timeout_s = float(
            getattr(settings, "HARNESS_FAKE_GUEST_CANCEL_TIMEOUT_SECONDS", 300.0)
        )

        def _run_background() -> None:
            close_old_connections()
            try:
                report: ReplayReport = replay_fake_guest(
                    job_key,
                    script_name,
                    base_url=base_url,
                    endpoint_base_url=endpoint_base_url,
                    speed=speed,
                    cancel_event=active_run.cancel_event,
                    poll_db_cancel=True,
                    cancel_wait_timeout_s=cancel_wait_timeout_s,
                    resume_launched=True,
                    pre_terminal_delay_s=pre_terminal_delay_s,
                    post_cancel_delay_s=post_cancel_delay_s,
                    listen_url_override=listen_url_override,
                    trial_active_delay_s=trial_active_delay_s,
                    trial_active_delay_ref=trial_active_delay_ref,
                    trial_grading_delay_s=trial_grading_delay_s,
                    trial_grading_delay_ref=trial_grading_delay_ref,
                    emit_usage_report=emit_usage_report,
                )
                logger.info(
                    "fake_guest_background_finished job_id=%s script=%s state=%s events=%s receipts=%s",
                    job_key,
                    report.script_name,
                    report.final_job_state,
                    report.events_sent,
                    report.receipts_sent,
                )
            except NothingToLaunch:
                logger.info(
                    "fake_guest_nothing_to_launch job_id=%s script=%s",
                    job_key,
                    script_name,
                )
            except Exception:
                logger.exception(
                    "fake_guest_background_failed job_id=%s script=%s",
                    job_key,
                    script_name,
                )
            finally:
                close_old_connections()
                _release_active_run(job_key, active_run.run_token)

        thread = threading.Thread(
            target=_run_background,
            name=workflow_id,
            daemon=True,
        )
        with _ACTIVE_RUNS_LOCK:
            active_run.thread = thread
        thread.start()
        started_background = True
        if dispatch_fault == FakeGuestDispatchFault.TIMEOUT:
            raise TimeoutError("fake_guest_dispatch_unconfirmed")
        return workflow_id
    finally:
        if not started_background:
            _release_active_run(job_key, active_run.run_token)


def signal_fake_guest_cancel(job_id: str) -> bool:
    """Signal a running fake guest to stop cleanly."""
    with _ACTIVE_RUNS_LOCK:
        active = _ACTIVE_RUNS.get(str(job_id))
    if active is None:
        return False
    active.cancel_event.set()
    return True


def is_fake_guest_workflow_running(job_id: str) -> bool:
    """Return True while an in-process fake guest run is active for job_id."""
    with _ACTIVE_RUNS_LOCK:
        return str(job_id) in _ACTIVE_RUNS


def wait_for_fake_guest_workflow(job_id: str, *, timeout: float = 10.0) -> bool:
    """Wait until an in-process fake guest run releases its slot. Returns True if done."""
    with _ACTIVE_RUNS_LOCK:
        active = _ACTIVE_RUNS.get(str(job_id))
    if active is None:
        return True
    return active.done_event.wait(timeout=timeout)


def dispatch_fake_agent_fix_issue_workflow(job_id: str) -> str:
    """Attach a live AgentFixRun in fake-guest mode when Temporal is disabled."""
    ensure_fake_guest_allowed(require_explicit_test_flag=True)
    from django.utils import timezone

    from simulate.models import AgentFixIssueJob, AgentFixRun
    from simulate.pydantic_schemas.agent_fix import FixRequest, FixStep, Surface
    from simulate.selectors.live_run import invalidate_live_run_snapshot

    issue_job = AgentFixIssueJob.no_workspace_objects.select_related(
        "environment", "baseline_run"
    ).get(id=job_id)
    baseline_run = issue_job.baseline_run
    if baseline_run is None or baseline_run.agent_version_id is None:
        return f"fake-agent-fix-issue-{job_id}"

    if issue_job.fix_run_id is None:
        launch = issue_job.launch if isinstance(issue_job.launch, dict) else {}
        raw_surfaces = launch.get("surfaces")
        surfaces = (
            [Surface(str(item)) for item in raw_surfaces]
            if isinstance(raw_surfaces, list) and raw_surfaces
            else [Surface.PROMPT]
        )
        scenario_keys = list(
            ((baseline_run.payload or {}).get("run_test") or {}).get("scenario_keys")
            or []
        )
        fix_request = FixRequest(
            target_scenario_keys=scenario_keys or ["scenario-01"],
            failing_sub_goals=["issue_reproduced"],
            surfaces=surfaces,
            budget_usd=float(launch.get("budget_usd") or 5.0),
            max_minutes=int(launch.get("max_minutes") or 30),
        ).model_dump(mode="json")
        fix_run = AgentFixRun.no_workspace_objects.create(
            organization=issue_job.organization,
            workspace=issue_job.workspace,
            environment=issue_job.environment,
            source_run=baseline_run,
            base_agent_version_id=baseline_run.agent_version_id,
            suite_version_id=baseline_run.suite_version_id,
            state=AgentFixRun.State.RUNNING,
            step=FixStep.REPRODUCE.value,
            stage="reproducing",
            request=fix_request,
            started_at=timezone.now(),
        )
        issue_job.fix_run = fix_run
        issue_job.save(update_fields=["fix_run", "updated_at"])
        baseline_run.fix_run = fix_run
        baseline_run.fix_label = "reproduce"
        baseline_run.save(update_fields=["fix_run", "fix_label", "updated_at"])
        if baseline_run.test_execution_id is not None:
            invalidate_live_run_snapshot(baseline_run.test_execution_id)

    return f"fake-agent-fix-issue-{job_id}"
