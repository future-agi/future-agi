"""Journey 1: Hosted harness sandbox queuing, polling, and cancel/cleanup."""

from __future__ import annotations

import os
import threading
import time
import uuid

try:
    from load.locustfiles import common
except ImportError:  # pragma: no cover - when invoked directly via locust -f
    import common  # type: ignore[no-redef]

JOURNEY = "j1"
TERMINAL_JOB_STATES = common.TERMINAL_JOB_STATES
build_harness_job_payload = common.build_harness_job_payload
extract_job_id = common.extract_job_id
extract_job_state = common.extract_job_state

# Default poll window (25 * 2s = 50s) exceeds MOCK_DAYTONA_BOOT_MAX_MS (30s)
# so non-cancelled jobs observe real completion callbacks.
DEFAULT_J1_MAX_POLLS = 25
DEFAULT_J1_POLL_INTERVAL_SECONDS = 2.0

runtime = common.JourneyRuntime(JOURNEY)

_j1_lock = threading.Lock()
_j1_completed_jobs = 0


def reset_j1_state() -> None:
    global _j1_completed_jobs
    with _j1_lock:
        _j1_completed_jobs = 0


def completed_j1_jobs() -> int:
    with _j1_lock:
        return _j1_completed_jobs


def _note_j1_completed() -> None:
    global _j1_completed_jobs
    with _j1_lock:
        _j1_completed_jobs += 1


def _require_j1_completed_job() -> str | None:
    if completed_j1_jobs() == 0:
        runtime.collector.record_request(
            name="j1_completed_job_required",
            request_class="write",
            elapsed_ms=0.0,
            failure_kind="other",
            phase="hold",
        )
        return "j1_completed_job_required"
    return None


runtime.register_stop_check(_require_j1_completed_job)
runtime.install_locust_hooks()


class Journey1Shape(common.ScaleLoadTestShape):
    journey = JOURNEY


class SandboxQueuingUser(common.ScaleUserBase):
    runtime = runtime
    wait_time = common.between(1.0, 2.5)
    _jobs_launched = 0

    @common.task
    def launch_poll_and_cleanup(self) -> None:
        if not self.org.get("harness_source_id"):
            return
        headers = common.api_key_headers(self.org)
        headers["Idempotency-Key"] = str(uuid.uuid4())
        status, body, _, _ = self.request_and_record(
            "POST",
            "/simulate/api/harness-jobs/",
            name="j1_harness_job_create",
            request_class="write",
            headers=headers,
            json_body=build_harness_job_payload(self.org),
        )
        if status not in (200, 201, 202):
            return
        job_id = extract_job_id(body)
        if not job_id:
            self.runtime.collector.record_request(
                name="j1_harness_job_id_missing",
                request_class="write",
                elapsed_ms=0.0,
                failure_kind="other",
                phase=self.runtime.collector.current_phase(),
            )
            return

        self._jobs_launched += 1
        poll_headers = common.api_key_headers(self.org)
        max_polls = int(os.getenv("SCALE_J1_MAX_POLLS", str(DEFAULT_J1_MAX_POLLS)))
        poll_interval = float(
            os.getenv(
                "SCALE_J1_POLL_INTERVAL_SECONDS",
                str(DEFAULT_J1_POLL_INTERVAL_SECONDS),
            )
        )
        cancel_every = int(os.getenv("SCALE_J1_CANCEL_EVERY", "5"))
        should_cancel = cancel_every > 0 and (self._jobs_launched % cancel_every == 0)

        launch_phase = self.runtime.collector.current_phase()
        state: str | None = None
        for idx in range(max_polls):
            now_phase = self.runtime.collector.current_phase()
            if now_phase in common.RECORDED_PHASES:
                launch_phase = now_phase
            p_status, p_body, _, _ = self.request_and_record(
                "GET",
                f"/simulate/api/harness-jobs/{job_id}/",
                name="j1_harness_job_poll",
                request_class="read",
                headers=poll_headers,
            )
            if p_status == 200:
                state = extract_job_state(p_body)
                if state == "completed":
                    if self.runtime.collector.current_phase() == "hold":
                        _note_j1_completed()
                    return
                if state in TERMINAL_JOB_STATES:
                    if not should_cancel:
                        self.runtime.collector.record_request(
                            name="j1_sandbox_completion_failed",
                            request_class="write",
                            elapsed_ms=0.0,
                            failure_kind="other",
                            phase=self.runtime.collector.current_phase()
                            or launch_phase,
                        )
                    return
            if should_cancel and idx == 0:
                break
            if poll_interval > 0:
                time.sleep(poll_interval)

        if state not in TERMINAL_JOB_STATES:
            if not should_cancel:
                self.runtime.collector.record_request(
                    name="j1_sandbox_completion_timeout",
                    request_class="write",
                    elapsed_ms=0.0,
                    failure_kind="other",
                    phase=self.runtime.collector.current_phase() or launch_phase,
                )
            self.request_and_record(
                "POST",
                f"/simulate/api/harness-jobs/{job_id}/cancel/",
                name="j1_harness_job_cancel",
                request_class="write",
                headers=poll_headers,
                json_body={"reason": "user_canceled"},
            )
