"""Smoke pass: step 1 of J5 (25 list pollers) + 1 mock-daytona sandbox launch."""

from __future__ import annotations

import os
import threading
import time
import uuid

try:
    from load.locustfiles import common
except ImportError:  # pragma: no cover - when invoked directly via locust -f
    import common  # type: ignore[no-redef]

TERMINAL_JOB_STATES = common.TERMINAL_JOB_STATES
build_harness_job_payload = common.build_harness_job_payload
extract_job_id = common.extract_job_id
extract_job_state = common.extract_job_state

JOURNEY = "smoke"

# Default poll window (25 * 2s = 50s) exceeds MOCK_DAYTONA_BOOT_MAX_MS (30s)
# so the smoke sandbox completes its full callback lifecycle.
DEFAULT_SMOKE_SANDBOX_POLLS = 25
DEFAULT_SMOKE_POLL_INTERVAL_SECONDS = 2.0

runtime = common.JourneyRuntime(JOURNEY)

_sandbox_lock = threading.Lock()
_sandbox_launched = False
_sandbox_completed = False


def reset_smoke_state() -> None:
    global _sandbox_launched, _sandbox_completed
    with _sandbox_lock:
        _sandbox_launched = False
        _sandbox_completed = False


def smoke_sandbox_completed() -> bool:
    with _sandbox_lock:
        return _sandbox_completed


def _note_smoke_completed() -> None:
    global _sandbox_completed
    with _sandbox_lock:
        _sandbox_completed = True


def _claim_single_sandbox_launch() -> bool:
    global _sandbox_launched
    with _sandbox_lock:
        if _sandbox_launched:
            return False
        _sandbox_launched = True
        return True


def _require_smoke_completed_job() -> str | None:
    if not smoke_sandbox_completed():
        runtime.collector.record_request(
            name="smoke_completed_job_required",
            request_class="write",
            elapsed_ms=0.0,
            failure_kind="other",
            phase="hold",
        )
        return "smoke_completed_job_required"
    return None


runtime.register_stop_check(_require_smoke_completed_job)
runtime.install_locust_hooks()


class SmokeShape(common.ScaleLoadTestShape):
    journey = JOURNEY


class SmokeUser(common.ScaleUserBase):
    runtime = runtime
    wait_time = common.between(1.0, 2.5)

    def _maybe_launch_single_sandbox(self) -> None:
        if self.runtime.collector.current_phase() != "hold":
            return
        if not self.org.get("harness_source_id"):
            return
        if not _claim_single_sandbox_launch():
            return
        headers = common.api_key_headers(self.org)
        headers["Idempotency-Key"] = str(uuid.uuid4())
        status, body, _, _ = self.request_and_record(
            "POST",
            "/simulate/api/harness-jobs/",
            name="smoke_sandbox_launch",
            request_class="write",
            headers=headers,
            json_body=build_harness_job_payload(self.org, journey=JOURNEY),
        )
        if status not in (200, 201, 202):
            return
        job_id = extract_job_id(body)
        if not job_id:
            self.runtime.collector.record_request(
                name="smoke_sandbox_job_id_missing",
                request_class="write",
                elapsed_ms=0.0,
                failure_kind="other",
                phase=self.runtime.collector.current_phase(),
            )
            return
        poll_headers = common.api_key_headers(self.org)
        max_polls = int(
            os.getenv("SCALE_SMOKE_SANDBOX_POLLS", str(DEFAULT_SMOKE_SANDBOX_POLLS))
        )
        poll_interval = float(
            os.getenv(
                "SCALE_SMOKE_POLL_INTERVAL_SECONDS",
                str(DEFAULT_SMOKE_POLL_INTERVAL_SECONDS),
            )
        )
        launch_phase = self.runtime.collector.current_phase()
        state: str | None = None
        for _ in range(max_polls):
            now_phase = self.runtime.collector.current_phase()
            if now_phase in common.RECORDED_PHASES:
                launch_phase = now_phase
            p_status, p_body, _, _ = self.request_and_record(
                "GET",
                f"/simulate/api/harness-jobs/{job_id}/",
                name="smoke_sandbox_poll",
                request_class="read",
                headers=poll_headers,
            )
            if p_status == 200:
                state = extract_job_state(p_body)
                if state == "completed":
                    _note_smoke_completed()
                    return
                if state in TERMINAL_JOB_STATES:
                    self.runtime.collector.record_request(
                        name="smoke_sandbox_completion_failed",
                        request_class="write",
                        elapsed_ms=0.0,
                        failure_kind="other",
                        phase=self.runtime.collector.current_phase() or launch_phase,
                    )
                    return
            if poll_interval > 0:
                time.sleep(poll_interval)
        if state not in TERMINAL_JOB_STATES:
            self.runtime.collector.record_request(
                name="smoke_sandbox_completion_timeout",
                request_class="write",
                elapsed_ms=0.0,
                failure_kind="other",
                phase=self.runtime.collector.current_phase() or launch_phase,
            )
            self.request_and_record(
                "POST",
                f"/simulate/api/harness-jobs/{job_id}/cancel/",
                name="smoke_sandbox_cancel",
                request_class="write",
                headers=poll_headers,
                json_body={"reason": "user_canceled"},
            )

    @common.task(4)
    def poll_harness_environments(self) -> None:
        self._maybe_launch_single_sandbox()
        if not self.org.get("access_token"):
            return
        self.request_and_record(
            "GET",
            "/simulate/api/harness-environments/",
            name="smoke_harness_environments_list",
            request_class="read",
            headers=common.bearer_headers(self.org),
        )

    @common.task(3)
    def poll_active_runs(self) -> None:
        if not self.org.get("access_token"):
            return
        self.request_and_record(
            "GET",
            "/simulate/run-tests/active/",
            name="smoke_active_runs_poll",
            request_class="read",
            headers=common.bearer_headers(self.org),
        )

    @common.task(2)
    def poll_workspace_list(self) -> None:
        if not self.org.get("access_token"):
            return
        self.request_and_record(
            "GET",
            "/accounts/workspace/list/",
            name="smoke_workspace_list",
            request_class="read",
            headers=common.bearer_headers(self.org),
        )
