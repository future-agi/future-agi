from __future__ import annotations

import logging
import threading

from django.conf import settings
from django.db import close_old_connections

from simulate.models import HostedHarnessJob
from simulate.testing.fake_guest.constants import (
    ALLOWED_FAKE_GUEST_ENV_TYPES,
    GuestDriver,
)
from simulate.testing.fake_guest.replayer import ReplayReport, replay_fake_guest

logger = logging.getLogger(__name__)

_ACTIVE_RUNS_LOCK = threading.Lock()
_ACTIVE_CANCEL_EVENTS: dict[str, threading.Event] = {}
_ACTIVE_THREADS: dict[str, threading.Thread] = {}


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


def dispatch_fake_guest_workflow(
    job_id: str,
    *,
    endpoint_base_url: str,
) -> str:
    """Start the fake guest instead of Temporal when HARNESS_GUEST_DRIVER=fake."""
    ensure_fake_guest_allowed(require_explicit_test_flag=True)
    job = HostedHarnessJob.no_workspace_objects.get(id=job_id)
    script_name = _resolve_script_for_job(job)
    speed = _resolve_speed_for_job(job)
    base_url = (
        str(getattr(settings, "HARNESS_FAKE_GUEST_BASE_URL", "") or "").strip() or None
    )
    run_sync = bool(
        getattr(
            settings,
            "HARNESS_FAKE_GUEST_SYNC",
            base_url is None
            and (
                getattr(settings, "TESTING", False) or getattr(settings, "TEST", False)
            ),
        )
    )
    workflow_id = f"fake-guest-{job_id}"
    cancel_event = threading.Event()

    with _ACTIVE_RUNS_LOCK:
        _ACTIVE_CANCEL_EVENTS[str(job_id)] = cancel_event

    if run_sync:
        try:
            replay_fake_guest(
                job,
                script_name,
                base_url=base_url,
                endpoint_base_url=endpoint_base_url,
                speed=speed,
                cancel_event=cancel_event,
            )
        finally:
            with _ACTIVE_RUNS_LOCK:
                _ACTIVE_CANCEL_EVENTS.pop(str(job_id), None)
        return workflow_id

    def _run_background() -> None:
        close_old_connections()
        try:
            report: ReplayReport = replay_fake_guest(
                str(job_id),
                script_name,
                base_url=base_url,
                endpoint_base_url=endpoint_base_url,
                speed=speed,
                cancel_event=cancel_event,
                poll_db_cancel=True,
            )
            logger.info(
                "fake_guest_background_finished job_id=%s script=%s state=%s events=%s receipts=%s",
                job_id,
                report.script_name,
                report.final_job_state,
                report.events_sent,
                report.receipts_sent,
            )
        except Exception:
            logger.exception(
                "fake_guest_background_failed job_id=%s script=%s",
                job_id,
                script_name,
            )
        finally:
            close_old_connections()
            with _ACTIVE_RUNS_LOCK:
                _ACTIVE_CANCEL_EVENTS.pop(str(job_id), None)
                _ACTIVE_THREADS.pop(str(job_id), None)

    thread = threading.Thread(
        target=_run_background,
        name=workflow_id,
        daemon=True,
    )
    with _ACTIVE_RUNS_LOCK:
        _ACTIVE_THREADS[str(job_id)] = thread
    thread.start()
    return workflow_id


def signal_fake_guest_cancel(job_id: str) -> bool:
    """Signal a running background fake guest to stop cleanly."""
    with _ACTIVE_RUNS_LOCK:
        event = _ACTIVE_CANCEL_EVENTS.get(str(job_id))
    if event is None:
        return False
    event.set()
    return True
