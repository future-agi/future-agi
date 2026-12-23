"""Journey 7: Open Reward Standard (ORS) RL trainer sessions and sandbox relay."""

from __future__ import annotations

import json
import os
import threading
import time

try:
    from load.locustfiles import common
except ImportError:  # pragma: no cover - when invoked directly via locust -f
    import common  # type: ignore[no-redef]

JOURNEY = "j7"
RL_PREFIX = "/simulate/api/rl/v1"

# Default boot poll window (45 * 1.0s = 45s) exceeds MOCK_DAYTONA_BOOT_MAX_MS (30s)
# so ORS sessions reach prompt/call instead of silently returning on starting.
DEFAULT_J7_BOOT_RETRIES = 45
DEFAULT_J7_BOOT_POLL_SECONDS = 1.0

runtime = common.JourneyRuntime(JOURNEY)

_j7_lock = threading.Lock()
_j7_ready_episodes = 0


def reset_j7_state() -> None:
    global _j7_ready_episodes
    with _j7_lock:
        _j7_ready_episodes = 0


def ready_j7_episodes() -> int:
    with _j7_lock:
        return _j7_ready_episodes


def _note_j7_ready_episode() -> None:
    global _j7_ready_episodes
    with _j7_lock:
        _j7_ready_episodes += 1


def _require_j7_ready_episode() -> str | None:
    if ready_j7_episodes() == 0:
        runtime.collector.record_request(
            name="j7_ready_episode_required",
            request_class="write",
            elapsed_ms=0.0,
            failure_kind="other",
            phase="hold",
        )
        return "j7_ready_episode_required"
    return None


runtime.register_stop_check(_require_j7_ready_episode)
runtime.install_locust_hooks()


class Journey7Shape(common.ScaleLoadTestShape):
    journey = JOURNEY


def parse_sse_session_id(body: bytes) -> str | None:
    """Extract the session id from ``POST /create_session`` SSE response bytes."""
    text = body.decode("utf-8", errors="replace")
    saw_task_event = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("event:"):
            saw_task_event = line.split(":", 1)[1].strip() == "task_id"
        elif line.startswith("data:") and saw_task_event:
            sid = line.split(":", 1)[1].strip()
            if sid:
                return sid
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if isinstance(data, dict):
        for key in ("session_id", "sid", "task_id"):
            if data.get(key):
                return str(data[key])
    return None


def parse_first_train_task(body: bytes, fallback: str) -> str:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return fallback
    if isinstance(data, dict):
        tasks = data.get("tasks")
        if isinstance(tasks, list) and tasks:
            return str(tasks[0])
    return fallback


def _is_starting_response(
    status_code: int, _body: bytes, headers: dict[str, str]
) -> bool:
    if status_code != 503:
        return False
    for key, value in headers.items():
        if key.lower() == "x-backend-state" and value.strip().lower() == "starting":
            return True
    return False


class RlTrainerSessionUser(common.ScaleUserBase):
    runtime = runtime
    wait_time = common.between(0.5, 1.5)

    @common.task
    def run_ors_episode(self) -> None:
        if not self.org.get("api_key") or not self.org.get("rl_env_name"):
            return
        base_headers = common.trainer_headers(self.org)
        status, body, _, _ = self.request_and_record(
            "POST",
            f"{RL_PREFIX}/create_session",
            name="j7_rl_create_session",
            request_class="write",
            headers=base_headers,
            json_body={},
        )
        if status != 200:
            return
        session_id = parse_sse_session_id(body)
        if not session_id:
            return

        sess_headers = common.trainer_headers(self.org, session_id=session_id)
        try:
            # TasksView accepts POST with {"split": "train"} on origin/dev.
            t_status, t_body, _, _ = self.request_and_record(
                "POST",
                f"{RL_PREFIX}/tasks",
                name="j7_rl_tasks",
                request_class="read",
                headers=sess_headers,
                json_body={"split": "train"},
            )
            fallback_task = str(self.org.get("rl_task_handle") or "scale-train-1")
            task_handle = (
                parse_first_train_task(t_body, fallback_task)
                if t_status == 200
                else fallback_task
            )

            max_boot_polls = int(
                os.getenv("SCALE_J7_BOOT_RETRIES", str(DEFAULT_J7_BOOT_RETRIES))
            )
            boot_sleep = float(
                os.getenv(
                    "SCALE_J7_BOOT_POLL_SECONDS", str(DEFAULT_J7_BOOT_POLL_SECONDS)
                )
            )
            episode_phase = self.runtime.collector.current_phase()
            episode_ready = False
            saw_starting = False
            for _ in range(max_boot_polls):
                now_phase = self.runtime.collector.current_phase()
                if now_phase in common.RECORDED_PHASES:
                    episode_phase = now_phase
                c_status, _, c_headers, _ = self.request_and_record(
                    "POST",
                    f"{RL_PREFIX}/create",
                    name="j7_rl_create",
                    request_class="write",
                    headers=sess_headers,
                    json_body={"task_spec": task_handle},
                    intentional_backpressure_check=_is_starting_response,
                )
                if c_status == 200:
                    episode_ready = True
                    break
                if _is_starting_response(c_status or 0, b"", c_headers):
                    saw_starting = True
                    if boot_sleep > 0:
                        time.sleep(boot_sleep)
                    continue
                break

            if not episode_ready:
                if saw_starting or max_boot_polls <= 0:
                    self.runtime.collector.record_request(
                        name="j7_rl_create_boot_timeout",
                        request_class="write",
                        elapsed_ms=0.0,
                        failure_kind="other",
                        phase=self.runtime.collector.current_phase() or episode_phase,
                    )
                return

            if self.runtime.collector.current_phase() == "hold":
                _note_j7_ready_episode()

            steps = int(os.getenv("SCALE_J7_EPISODE_STEPS", "5"))
            for step in range(steps):
                self.request_and_record(
                    "POST",
                    f"{RL_PREFIX}/prompt",
                    name="j7_rl_prompt",
                    request_class="other",
                    headers=sess_headers,
                    json_body={},
                    series_kind="relay_overhead_ms",
                )
                self.request_and_record(
                    "POST",
                    f"{RL_PREFIX}/call",
                    name="j7_rl_call",
                    request_class="other",
                    headers=sess_headers,
                    json_body={"name": "step", "arguments": {"turn": step}},
                    series_kind="relay_overhead_ms",
                )
        finally:
            try:
                self.request_and_record(
                    "POST",
                    f"{RL_PREFIX}/delete",
                    name="j7_rl_delete",
                    request_class="write",
                    headers=sess_headers,
                    json_body={},
                )
            finally:
                self.request_and_record(
                    "POST",
                    f"{RL_PREFIX}/delete_session",
                    name="j7_rl_delete_session",
                    request_class="write",
                    headers=sess_headers,
                    json_body={},
                )
