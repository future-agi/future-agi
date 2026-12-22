"""Journey 1: Hosted harness sandbox queuing, polling, and cancel/cleanup."""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any

try:
    from load.locustfiles import common
except ImportError:  # pragma: no cover - when invoked directly via locust -f
    import common  # type: ignore[no-redef]

JOURNEY = "j1"
TERMINAL_JOB_STATES = frozenset({"completed", "failed", "canceled"})

runtime = common.JourneyRuntime(JOURNEY)
runtime.install_locust_hooks()


class Journey1Shape(common.ScaleLoadTestShape):
    journey = JOURNEY


def build_harness_job_payload(
    org: dict[str, Any], *, journey: str = JOURNEY
) -> dict[str, Any]:
    """Build a HostedHarnessJob create payload using a pre-seeded MinIO archive."""
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "archive",
            "archive_artifact_id": str(org["harness_source_id"]),
            "visibility": "public",
        },
        "agent": {
            "connector": "auto",
            "config": {},
        },
        "scenario_count": 1,
        "artifacts": {
            "level": "metadata-only",
        },
        "metadata": {
            "scale_journey": journey,
        },
    }


def extract_job_id(body: bytes) -> str | None:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if isinstance(data, dict):
        job = data.get("job")
        if isinstance(job, dict) and job.get("id"):
            return str(job["id"])
        if data.get("id"):
            return str(data["id"])
    return None


def extract_job_state(body: bytes) -> str | None:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if isinstance(data, dict):
        st = data.get("status")
        if isinstance(st, dict) and isinstance(st.get("state"), str):
            return st["state"]
        if isinstance(data.get("state"), str):
            return data["state"]
    return None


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
            return

        self._jobs_launched += 1
        poll_headers = common.api_key_headers(self.org)
        max_polls = int(os.getenv("SCALE_J1_MAX_POLLS", "6"))
        poll_interval = float(os.getenv("SCALE_J1_POLL_INTERVAL_SECONDS", "2.0"))
        cancel_every = int(os.getenv("SCALE_J1_CANCEL_EVERY", "5"))
        should_cancel = cancel_every > 0 and (self._jobs_launched % cancel_every == 0)

        state: str | None = None
        for idx in range(max_polls):
            p_status, p_body, _, _ = self.request_and_record(
                "GET",
                f"/simulate/api/harness-jobs/{job_id}/",
                name="j1_harness_job_poll",
                request_class="read",
                headers=poll_headers,
            )
            if p_status == 200:
                state = extract_job_state(p_body)
                if state in TERMINAL_JOB_STATES:
                    return
            if should_cancel and idx == 0:
                break
            if poll_interval > 0:
                time.sleep(poll_interval)

        if state not in TERMINAL_JOB_STATES:
            self.request_and_record(
                "POST",
                f"/simulate/api/harness-jobs/{job_id}/cancel/",
                name="j1_harness_job_cancel",
                request_class="write",
                headers=poll_headers,
                json_body={"reason": "user_canceled"},
            )
