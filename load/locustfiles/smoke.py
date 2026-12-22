"""Smoke pass: step 1 of J5 (25 list pollers) + 1 mock-daytona sandbox launch."""

from __future__ import annotations

import os
import threading
import time
import uuid

try:
    from load.locustfiles import common
    from load.locustfiles.j1_sandbox_queuing import (
        TERMINAL_JOB_STATES,
        build_harness_job_payload,
        extract_job_id,
        extract_job_state,
    )
except ImportError:  # pragma: no cover - when invoked directly via locust -f
    import common  # type: ignore[no-redef]
    from j1_sandbox_queuing import (  # type: ignore[no-redef]
        TERMINAL_JOB_STATES,
        build_harness_job_payload,
        extract_job_id,
        extract_job_state,
    )

JOURNEY = "smoke"

runtime = common.JourneyRuntime(JOURNEY)
runtime.install_locust_hooks()

_sandbox_lock = threading.Lock()
_sandbox_launched = False


def reset_smoke_state() -> None:
    global _sandbox_launched
    with _sandbox_lock:
        _sandbox_launched = False


def _claim_single_sandbox_launch() -> bool:
    global _sandbox_launched
    with _sandbox_lock:
        if _sandbox_launched:
            return False
        _sandbox_launched = True
        return True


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
            return
        poll_headers = common.api_key_headers(self.org)
        max_polls = int(os.getenv("SCALE_SMOKE_SANDBOX_POLLS", "6"))
        poll_interval = float(os.getenv("SCALE_SMOKE_POLL_INTERVAL_SECONDS", "2.0"))
        state: str | None = None
        for _ in range(max_polls):
            p_status, p_body, _, _ = self.request_and_record(
                "GET",
                f"/simulate/api/harness-jobs/{job_id}/",
                name="smoke_sandbox_poll",
                request_class="read",
                headers=poll_headers,
            )
            if p_status == 200:
                state = extract_job_state(p_body)
                if state in TERMINAL_JOB_STATES:
                    return
            if poll_interval > 0:
                time.sleep(poll_interval)
        if state not in TERMINAL_JOB_STATES:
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
