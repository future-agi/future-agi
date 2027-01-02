"""Journey 2: Epoch fan-out (x2 epochs x3 calls x3 evals) and results polling."""

from __future__ import annotations

import json
import os
import time
from typing import Any

try:
    from load.locustfiles import common
except ImportError:  # pragma: no cover - when invoked directly via locust -f
    import common  # type: ignore[no-redef]

JOURNEY = "j2"
TERMINAL_EXEC_STATES = frozenset({"completed", "failed", "cancelled"})

runtime = common.JourneyRuntime(JOURNEY)
runtime.install_locust_hooks()


class Journey2Shape(common.ScaleLoadTestShape):
    journey = JOURNEY


def extract_execution_id(body: bytes) -> str | None:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if isinstance(data, dict):
        if data.get("execution_id"):
            return str(data["execution_id"])
        nested = data.get("result")
        if isinstance(nested, dict) and nested.get("execution_id"):
            return str(nested["execution_id"])
    return None


def extract_execution_status(body: bytes) -> str | None:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if isinstance(data, dict):
        if isinstance(data.get("status"), str):
            return data["status"]
        nested = data.get("result")
        if isinstance(nested, dict) and isinstance(nested.get("status"), str):
            return nested["status"]
    return None


class EpochFanoutUser(common.ScaleUserBase):
    runtime = runtime
    wait_time = common.between(1.0, 3.0)

    def _run_epoch(self, run_test_id: str, headers: dict[str, str]) -> str | None:
        payload: dict[str, Any] = {"select_all": True}
        status, body, _, _ = self.request_and_record(
            "POST",
            f"/simulate/run-tests/{run_test_id}/execute/",
            name="j2_run_test_execute",
            request_class="write",
            headers=headers,
            json_body=payload,
        )
        if status not in (200, 201, 202):
            return None
        return extract_execution_id(body)

    def _poll_execution(self, execution_id: str, headers: dict[str, str]) -> None:
        max_polls = int(os.getenv("SCALE_J2_MAX_POLLS", "6"))
        poll_interval = float(os.getenv("SCALE_J2_POLL_INTERVAL_SECONDS", "2.0"))
        for _ in range(max_polls):
            p_status, p_body, _, _ = self.request_and_record(
                "GET",
                f"/simulate/test-executions/{execution_id}/status/",
                name="j2_execution_status",
                request_class="read",
                headers=headers,
            )
            if (
                p_status == 200
                and extract_execution_status(p_body) in TERMINAL_EXEC_STATES
            ):
                break
            if poll_interval > 0:
                time.sleep(poll_interval)
        self.request_and_record(
            "GET",
            f"/simulate/test-executions/{execution_id}/",
            name="j2_execution_detail",
            request_class="read",
            headers=headers,
        )
        self.request_and_record(
            "GET",
            f"/simulate/v3/test-executions/{execution_id}/calls/",
            name="j2_execution_calls",
            request_class="read",
            headers=headers,
        )

    @common.task
    def execute_two_epochs(self) -> None:
        run_test_id = str(self.org.get("run_test_id") or "")
        if not run_test_id:
            return
        headers = common.api_key_headers(self.org)
        epochs = int(os.getenv("SCALE_J2_EPOCHS", "2"))
        execution_ids: list[str] = []
        for _ in range(epochs):
            exec_id = self._run_epoch(run_test_id, headers)
            if exec_id:
                execution_ids.append(exec_id)
        for exec_id in execution_ids:
            self._poll_execution(exec_id, headers)
