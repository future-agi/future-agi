from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass

from django.conf import settings
from django.db import close_old_connections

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


def is_fake_guest_driver_active() -> bool:
    if configured_guest_driver() != GuestDriver.FAKE:
        return False
    ensure_fake_guest_allowed(require_explicit_test_flag=True)
    return True


def _resolve_script_for_job(job: HostedHarnessJob) -> str:
    metadata = (job.payload or {}).get("metadata") or {}
    override = metadata.get("fake_guest_script")
    if isinstance(override, str) and override.strip():
        return override.strip()
    return str(
        getattr(settings, "HARNESS_FAKE_GUEST_SCRIPT", "voice_vapi_happy")
        or "voice_vapi_happy"
    ).strip()


def _resolve_speed_for_job(job: HostedHarnessJob) -> float:
    metadata = (job.payload or {}).get("metadata") or {}
    override = metadata.get("fake_guest_speed")
    if isinstance(override, (int, float)) and not isinstance(override, bool):
        return float(override)
    raw = getattr(settings, "HARNESS_FAKE_GUEST_SPEED", 0.0)
    return float(raw or 0.0)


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

        script_name = _resolve_script_for_job(job)
        speed = _resolve_speed_for_job(job)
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
                )
            except NothingToLaunch:
                logger.info(
                    "fake_guest_nothing_to_launch job_id=%s script=%s",
                    job_key,
                    script_name,
                )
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
