"""2-second container, cgroup, host, Postgres, ClickHouse, and CPU resource sampler.

Emits ``scale-resources/1`` JSON validated by ``load/scale_check/scale_inputs.py``.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

RESOURCES_SCHEMA = "scale-resources/1"
DEFAULT_STACK_CORES = (0, 1, 2, 3, 4, 5)
DEFAULT_CLICKHOUSE_LIMIT_BYTES = 3 * 1024**3
DEFAULT_HOST_RAM_BYTES = 32 * 1024**3
DEFAULT_FINAL_READ_RETRIES = 3
DEFAULT_FINAL_READ_RETRY_SLEEP_SECONDS = 1.0

_SAFE_DOCKER_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "TERM",
        "XDG_RUNTIME_DIR",
        "DOCKER_CONFIG",
    }
)

LONG_RUNNING_SERVICES = frozenset(
    {
        "agentcc-gateway",
        "attachments-origin",
        "attachments-s3",
        "backend",
        "clickhouse",
        "code-executor",
        "fi-collector",
        "fi-property-catalog-consumer",
        "frontend",
        "link-canary",
        "link-worker-canary",
        "minio",
        "mock-daytona",
        "mock-google",
        "mock-llm",
        "mock-slack",
        "peerdb-catalog",
        "peerdb-flow-api",
        "peerdb-flow-snapshot-worker",
        "peerdb-flow-worker",
        "peerdb-minio",
        "peerdb-server",
        "peerdb-temporal",
        "pgbouncer",
        "postgres",
        "property-catalog-kafka",
        "redis",
        "scale-omega-investigator",
        "skills-fakes",
        "temporal",
    }
)


def build_safe_docker_env(
    source_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a minimal allowlisted environment for resource-sampling docker calls."""
    src = os.environ if source_env is None else source_env
    return {k: v for k, v in src.items() if k in _SAFE_DOCKER_ENV_KEYS}


def _is_long_running_service(name: str) -> bool:
    return name in LONG_RUNNING_SERVICES or name.startswith("worker-")


class ResourceCoverageError(RuntimeError):
    """Raised when ResourceSampler.stop(require_reads=True) fails source coverage checks."""

    def __init__(self, message: str, resources: dict[str, Any]) -> None:
        super().__init__(message)
        self.resources = resources


_PG_STAT_QUERY = (
    "SELECT COUNT(*), "
    "COUNT(*) FILTER (WHERE state IN ('active', 'idle in transaction', 'idle in transaction (aborted)')) "
    "FROM pg_stat_activity;"
)
_POOL_WAIT_RE = re.compile(r"query_wait_timeout|pool_wait_timeout", re.IGNORECASE)


def parse_vmstat_oom_kill(text: str) -> int:
    """Parse ``oom_kill`` counter from ``/proc/vmstat`` text (0 if absent)."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "oom_kill":
            try:
                return max(0, int(parts[1]))
            except ValueError:
                return 0
    return 0


def parse_meminfo(text: str) -> tuple[int, int]:
    """Return ``(ram_total_bytes, ram_used_bytes)`` from ``/proc/meminfo`` text."""
    values_kb: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        fields = rest.strip().split()
        if not fields:
            continue
        try:
            values_kb[key.strip()] = int(fields[0])
        except ValueError:
            continue
    total_kb = values_kb.get("MemTotal", 0)
    if total_kb <= 0:
        return 0, 0
    if "MemAvailable" in values_kb:
        avail_kb = values_kb["MemAvailable"]
    else:
        avail_kb = (
            values_kb.get("MemFree", 0)
            + values_kb.get("Buffers", 0)
            + values_kb.get("Cached", 0)
        )
    used_kb = max(0, total_kb - min(total_kb, avail_kb))
    return total_kb * 1024, used_kb * 1024


def parse_cgroup_memory_events(text: str) -> int:
    """Parse ``oom_kill`` count from cgroup v2 ``memory.events``."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "oom_kill":
            try:
                return max(0, int(parts[1]))
            except ValueError:
                return 0
    return 0


def parse_cgroup_memory_bytes(text: str) -> int:
    """Parse byte count from cgroup v2 ``memory.peak`` or ``memory.current``."""
    cleaned = text.strip()
    if not cleaned or cleaned == "max":
        return 0
    try:
        return max(0, int(cleaned))
    except ValueError:
        return 0


def parse_proc_stat_cpus(
    text: str, cores: Sequence[int] = DEFAULT_STACK_CORES
) -> dict[int, tuple[int, int]]:
    """Parse per-core ``(total_jiffies, busy_jiffies)`` from ``/proc/stat``."""
    wanted = {int(c) for c in cores}
    out: dict[int, tuple[int, int]] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or not parts[0].startswith("cpu") or parts[0] == "cpu":
            continue
        suffix = parts[0][3:]
        if not suffix.isdigit():
            continue
        cpu_idx = int(suffix)
        if cpu_idx not in wanted:
            continue
        try:
            nums = [int(x) for x in parts[1:]]
        except ValueError:
            continue
        if len(nums) < 4:
            continue
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        busy = max(0, total - idle)
        out[cpu_idx] = (total, busy)
    return out


def compute_stack_cores_utilization_pct(
    prev: Mapping[int, tuple[int, int]],
    curr: Mapping[int, tuple[int, int]],
) -> float | None:
    """Compute average utilization % across monitored stack cores between two snapshots."""
    shared = sorted(set(prev) & set(curr))
    if not shared:
        return None
    total_delta = 0
    busy_delta = 0
    for cpu in shared:
        dt = curr[cpu][0] - prev[cpu][0]
        db = curr[cpu][1] - prev[cpu][1]
        if dt > 0:
            total_delta += dt
            busy_delta += max(0, min(db, dt))
    if total_delta <= 0:
        return None
    return 100.0 * busy_delta / total_delta


def parse_pg_stat_activity(text: str) -> tuple[int, int]:
    """Parse ``total,active_plus_idle_in_tx`` output from psql ``-At -F,``."""
    cleaned = text.strip()
    if not cleaned:
        return 0, 0
    line = cleaned.splitlines()[-1].strip()
    parts = [p.strip() for p in line.split(",")]
    if len(parts) != 2:
        return 0, 0
    try:
        return max(0, int(parts[0])), max(0, int(parts[1]))
    except ValueError:
        return 0, 0


def parse_docker_inspect_containers(json_text: str) -> list[dict[str, Any]]:
    """Extract container status, restart, OOM, PID, and memory limit fields from ``docker inspect``."""
    raw = json.loads(json_text)
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        labels = (item.get("Config") or {}).get("Labels") or {}
        service_name = labels.get("com.docker.compose.service")
        raw_name = str(item.get("Name") or "").lstrip("/")
        name = str(service_name or raw_name or item.get("Id", "")[:12])
        state = item.get("State") or {}
        host_cfg = item.get("HostConfig") or {}
        raw_status = state.get("Status")
        raw_running = state.get("Running")
        if raw_status is not None and str(raw_status).strip():
            status = str(raw_status).strip().lower()
            running = (
                bool(raw_running)
                if isinstance(raw_running, bool)
                else (status == "running")
            )
        elif isinstance(raw_running, bool):
            running = raw_running
            status = "running" if running else "exited"
        else:
            running = True
            status = "running"
        out.append(
            {
                "id": str(item.get("Id") or ""),
                "name": name,
                "status": status,
                "running": running,
                "exit_code": int(state.get("ExitCode", 0) or 0),
                "oom_killed": bool(state.get("OOMKilled", False)),
                "restart_count": max(0, int(item.get("RestartCount", 0) or 0)),
                "pid": max(0, int(state.get("Pid", 0) or 0)),
                "memory_limit_bytes": max(0, int(host_cfg.get("Memory", 0) or 0)),
            }
        )
    return out


def count_pool_wait_timeouts(log_text: str) -> int:
    """Count ClickHouse / PgBouncer pool wait timeout occurrences in log text."""
    return len(_POOL_WAIT_RE.findall(log_text or ""))


def cgroup_dir_for_pid(
    pid: int, proc_root: pathlib.Path = pathlib.Path("/proc")
) -> pathlib.Path | None:
    """Resolve cgroup v2 directory path for a container PID."""
    if pid <= 0:
        return None
    cgroup_file = proc_root / str(pid) / "cgroup"
    try:
        content = cgroup_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in content.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3 and parts[0] == "0":
            rel = parts[2].strip().lstrip("/")
            return pathlib.Path("/sys/fs/cgroup") / rel
    return None


@dataclass
class ContainerSample:
    name: str
    oom_killed: bool = False
    restart_count: int = 0
    cgroup_oom_kill: int = 0
    memory_peak_bytes: int = 0
    memory_limit_bytes: int = 0
    status: str = "running"
    exit_code: int = 0


class ResourceTracker:
    """Accumulates 2-second samples into a single ``scale-resources/1`` snapshot."""

    def __init__(
        self,
        *,
        baseline_host_oom_kill: int = 0,
        host_ram_total_bytes: int = DEFAULT_HOST_RAM_BYTES,
        clickhouse_limit_bytes: int = DEFAULT_CLICKHOUSE_LIMIT_BYTES,
        pin_threshold_pct: float = 95.0,
    ) -> None:
        self._lock = threading.Lock()
        self.baseline_host_oom_kill = max(0, int(baseline_host_oom_kill))
        self.latest_host_oom_kill = self.baseline_host_oom_kill
        self.host_ram_total_bytes = max(1, int(host_ram_total_bytes))
        self.host_ram_peak_bytes = 0
        self.pg_total_peak = 0
        self.pg_active_peak = 0
        self.ch_memory_peak_bytes = 0
        self.ch_memory_limit_bytes = max(1, int(clickhouse_limit_bytes))
        self.ch_pool_wait_timeouts = 0
        self.pin_threshold_pct = float(pin_threshold_pct)
        self._containers: dict[str, dict[str, Any]] = {}
        self._seen_running: set[str] = set()
        self._prev_cpu: dict[int, tuple[int, int]] | None = None
        self._prev_cpu_ts: float | None = None
        self._current_pin_streak: float = 0.0
        self.max_pin_streak_seconds: float = 0.0
        self._in_hold = False

    def set_in_hold(self, active: bool) -> None:
        with self._lock:
            if not active:
                self._current_pin_streak = 0.0
            self._in_hold = bool(active)

    def record_sample(
        self,
        *,
        timestamp: float,
        containers: Sequence[ContainerSample] = (),
        host_oom_kill: int | None = None,
        host_ram_total_bytes: int | None = None,
        host_ram_used_bytes: int | None = None,
        pg_total_connections: int | None = None,
        pg_active_plus_idle_in_tx: int | None = None,
        clickhouse_pool_wait_timeouts: int | None = None,
        cpu_jiffies: Mapping[int, tuple[int, int]] | None = None,
        in_hold: bool | None = None,
    ) -> None:
        with self._lock:
            hold_active = self._in_hold if in_hold is None else bool(in_hold)
            if containers:
                seen_in_sample = {item.name for item in containers}
                for name, entry in self._containers.items():
                    if name not in seen_in_sample and (
                        name in self._seen_running or _is_long_running_service(name)
                    ):
                        entry["status"] = "missing"
            for item in containers:
                entry = self._containers.get(item.name)
                status = str(item.status or "running").strip().lower()
                if entry is None:
                    entry = {
                        "name": item.name,
                        "status": status,
                        "exit_code": int(item.exit_code),
                        "oom_killed": False,
                        "restart_count": 0,
                        "cgroup_oom_kill": 0,
                        "memory_peak_bytes": 0,
                    }
                    self._containers[item.name] = entry
                if status == "running":
                    self._seen_running.add(item.name)
                entry["status"] = status
                entry["exit_code"] = int(item.exit_code)
                entry["oom_killed"] = bool(entry["oom_killed"] or item.oom_killed)
                entry["restart_count"] = max(
                    entry["restart_count"], max(0, int(item.restart_count))
                )
                entry["cgroup_oom_kill"] = max(
                    entry["cgroup_oom_kill"], max(0, int(item.cgroup_oom_kill))
                )
                entry["memory_peak_bytes"] = max(
                    entry["memory_peak_bytes"], max(0, int(item.memory_peak_bytes))
                )
                if item.name == "clickhouse":
                    self.ch_memory_peak_bytes = max(
                        self.ch_memory_peak_bytes, entry["memory_peak_bytes"]
                    )
                    if item.memory_limit_bytes > 0:
                        self.ch_memory_limit_bytes = int(item.memory_limit_bytes)

            if host_oom_kill is not None:
                self.latest_host_oom_kill = max(
                    self.latest_host_oom_kill, int(host_oom_kill)
                )
            if host_ram_total_bytes is not None and host_ram_total_bytes > 0:
                self.host_ram_total_bytes = int(host_ram_total_bytes)
            if host_ram_used_bytes is not None:
                self.host_ram_peak_bytes = max(
                    self.host_ram_peak_bytes, max(0, int(host_ram_used_bytes))
                )
            if pg_total_connections is not None:
                self.pg_total_peak = max(
                    self.pg_total_peak, max(0, int(pg_total_connections))
                )
            if pg_active_plus_idle_in_tx is not None:
                self.pg_active_peak = max(
                    self.pg_active_peak, max(0, int(pg_active_plus_idle_in_tx))
                )
            if clickhouse_pool_wait_timeouts is not None:
                self.ch_pool_wait_timeouts = max(
                    self.ch_pool_wait_timeouts,
                    max(0, int(clickhouse_pool_wait_timeouts)),
                )

            if cpu_jiffies is not None:
                if self._prev_cpu is not None and self._prev_cpu_ts is not None:
                    dt = max(0.0, float(timestamp) - self._prev_cpu_ts)
                    util = compute_stack_cores_utilization_pct(
                        self._prev_cpu, cpu_jiffies
                    )
                    if (
                        hold_active
                        and util is not None
                        and util >= self.pin_threshold_pct
                    ):
                        self._current_pin_streak += dt
                        self.max_pin_streak_seconds = max(
                            self.max_pin_streak_seconds, self._current_pin_streak
                        )
                    else:
                        self._current_pin_streak = 0.0
                self._prev_cpu = dict(cpu_jiffies)
                self._prev_cpu_ts = float(timestamp)

    def stopped_long_running(self) -> list[dict[str, Any]]:
        """Return containers that stopped unexpectedly during or before the run."""
        with self._lock:
            stopped: list[dict[str, Any]] = []
            for name in sorted(self._containers):
                entry = self._containers[name]
                status = str(entry.get("status") or "running")
                exit_code = int(entry.get("exit_code", 0) or 0)
                if status == "running":
                    continue
                if (
                    name in self._seen_running
                    or exit_code != 0
                    or _is_long_running_service(name)
                ):
                    stopped.append(dict(entry))
            return stopped

    def to_resources_dict(self) -> dict[str, Any]:
        with self._lock:
            containers = [
                dict(self._containers[name]) for name in sorted(self._containers)
            ]
            oom_delta = max(0, self.latest_host_oom_kill - self.baseline_host_oom_kill)
            return {
                "schema": RESOURCES_SCHEMA,
                "containers": containers,
                "host": {
                    "oom_kill_delta": oom_delta,
                    "ram_peak_bytes": int(self.host_ram_peak_bytes),
                    "ram_total_bytes": int(self.host_ram_total_bytes),
                },
                "postgres": {
                    "total_connections_peak": int(self.pg_total_peak),
                    "active_plus_idle_in_tx_peak": int(self.pg_active_peak),
                },
                "clickhouse": {
                    "memory_peak_bytes": int(self.ch_memory_peak_bytes),
                    "memory_limit_bytes": int(self.ch_memory_limit_bytes),
                    "pool_wait_timeouts": int(self.ch_pool_wait_timeouts),
                },
                "stack_cores": {
                    "max_seconds_at_or_above_95_pct_during_hold": round(
                        self.max_pin_streak_seconds, 3
                    )
                },
            }


def _default_run_cmd(argv: Sequence[str], timeout: float = 10.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            list(argv),
            env=build_safe_docker_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        # docker logs splits container output across stdout and stderr; combine both for log scans.
        if len(argv) >= 2 and argv[0] == "docker" and argv[1] == "logs":
            combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
            return proc.returncode, combined
        return proc.returncode, proc.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _read_text_optional(path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


class ResourceSampler:
    """Background 2-second sampler driving ``ResourceTracker`` on a live host."""

    def __init__(
        self,
        *,
        compose_project: str,
        pg_container: str,
        pg_user: str = "futureagi",
        pg_db: str = "futureagi",
        backend_container: str | None = None,
        pgbouncer_container: str | None = None,
        interval_seconds: float = 2.0,
        runner: Callable[[Sequence[str], float], tuple[int, str]] | None = None,
        proc_root: pathlib.Path = pathlib.Path("/proc"),
        clock: Callable[[], float] | None = None,
        final_read_retries: int = DEFAULT_FINAL_READ_RETRIES,
        final_read_retry_sleep: float = DEFAULT_FINAL_READ_RETRY_SLEEP_SECONDS,
    ) -> None:
        self.compose_project = compose_project
        self.pg_container = pg_container
        self.pg_user = pg_user
        self.pg_db = pg_db
        self.backend_container = backend_container
        self.pgbouncer_container = pgbouncer_container
        self.interval_seconds = max(0.2, float(interval_seconds))
        self._run = runner or _default_run_cmd
        self._proc_root = proc_root
        self._clock = clock or time.monotonic
        self.final_read_retries = max(0, int(final_read_retries))
        self.final_read_retry_sleep = max(0.0, float(final_read_retry_sleep))

        baseline_oom = parse_vmstat_oom_kill(
            _read_text_optional(self._proc_root / "vmstat")
        )
        ram_total, _ = parse_meminfo(_read_text_optional(self._proc_root / "meminfo"))
        self.tracker = ResourceTracker(
            baseline_host_oom_kill=baseline_oom,
            host_ram_total_bytes=ram_total or DEFAULT_HOST_RAM_BYTES,
        )
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._run_start_utc = datetime.datetime.now(datetime.UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        self._reads_lock = threading.Lock()
        self._in_hold = False
        self._saw_hold = False
        self.container_reads_ok = 0
        self.container_reads_failed = 0
        self.hold_container_reads_ok = 0
        self.hold_container_reads_failed = 0
        self.last_container_read_ok: bool | None = None
        self.pg_reads_ok = 0
        self.pg_reads_failed = 0
        self.hold_pg_reads_ok = 0
        self.hold_pg_reads_failed = 0
        self.last_pg_read_ok: bool | None = None
        self.host_reads_ok = 0
        self.host_reads_failed = 0
        self.hold_host_reads_ok = 0
        self.hold_host_reads_failed = 0
        self.last_host_read_ok: bool | None = None

    def set_in_hold(self, active: bool) -> None:
        with self._reads_lock:
            self._in_hold = bool(active)
            if active:
                self._saw_hold = True
        self.tracker.set_in_hold(active)
        if active:
            self._wake_event.set()

    def _sample_containers(self) -> list[ContainerSample] | None:
        rc, ids_out = self._run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={self.compose_project}",
                "-q",
            ],
            10.0,
        )
        if rc != 0:
            return None
        ids = [line.strip() for line in ids_out.splitlines() if line.strip()]
        if not ids:
            return None
        rc, inspect_out = self._run(["docker", "inspect", "--", *ids], 15.0)
        if rc != 0 or not inspect_out.strip():
            return None
        try:
            inspected = parse_docker_inspect_containers(inspect_out)
        except ValueError:
            return None
        samples: list[ContainerSample] = []
        for item in inspected:
            cg_dir = cgroup_dir_for_pid(item["pid"], proc_root=self._proc_root)
            cg_oom = 0
            mem_peak = 0
            if cg_dir is not None:
                cg_oom = parse_cgroup_memory_events(
                    _read_text_optional(cg_dir / "memory.events")
                )
                mem_peak = parse_cgroup_memory_bytes(
                    _read_text_optional(cg_dir / "memory.peak")
                ) or parse_cgroup_memory_bytes(
                    _read_text_optional(cg_dir / "memory.current")
                )
            samples.append(
                ContainerSample(
                    name=item["name"],
                    oom_killed=item["oom_killed"],
                    restart_count=item["restart_count"],
                    cgroup_oom_kill=cg_oom,
                    memory_peak_bytes=mem_peak,
                    memory_limit_bytes=item["memory_limit_bytes"],
                    status=item["status"],
                    exit_code=item["exit_code"],
                )
            )
        return samples

    def _collect_pool_waits(self) -> int | None:
        log_targets = [
            c for c in (self.backend_container, self.pgbouncer_container) if c
        ]
        if not log_targets:
            return None
        total_waits = 0
        saw_logs = False
        for container in log_targets:
            rc, logs_out = self._run(
                [
                    "docker",
                    "logs",
                    "--since",
                    self._run_start_utc,
                    "--",
                    container,
                ],
                30.0,
            )
            if rc == 0:
                saw_logs = True
                total_waits += count_pool_wait_timeouts(logs_out)
        return total_waits if saw_logs else None

    def _read_sources(self) -> dict[str, Any]:
        containers = self._sample_containers()
        vmstat_text = _read_text_optional(self._proc_root / "vmstat")
        meminfo_text = _read_text_optional(self._proc_root / "meminfo")
        stat_text = _read_text_optional(self._proc_root / "stat")

        host_oom = parse_vmstat_oom_kill(vmstat_text) if vmstat_text else None
        ram_total, ram_used = (
            parse_meminfo(meminfo_text) if meminfo_text else (None, None)
        )
        cpu_jiffies = parse_proc_stat_cpus(stat_text) if stat_text else None

        pg_total: int | None = None
        pg_active: int | None = None
        pg_ok = False
        if self.pg_container:
            rc, pg_out = self._run(
                [
                    "docker",
                    "exec",
                    self.pg_container,
                    "psql",
                    "-U",
                    self.pg_user,
                    "-d",
                    self.pg_db,
                    "-X",
                    "-At",
                    "-F,",
                    "-c",
                    _PG_STAT_QUERY,
                ],
                10.0,
            )
            if rc == 0 and pg_out.strip():
                pg_total, pg_active = parse_pg_stat_activity(pg_out)
                pg_ok = True

        host_ok = bool(meminfo_text and vmstat_text and stat_text)
        containers_ok = containers is not None
        all_ok = containers_ok and (not self.pg_container or pg_ok) and host_ok
        return {
            "containers": containers,
            "containers_ok": containers_ok,
            "host_oom": host_oom,
            "ram_total": ram_total,
            "ram_used": ram_used,
            "cpu_jiffies": cpu_jiffies,
            "pg_total": pg_total,
            "pg_active": pg_active,
            "pg_ok": pg_ok,
            "host_ok": host_ok,
            "all_ok": all_ok,
        }

    def _commit_sample(
        self,
        raw: dict[str, Any],
        *,
        in_hold_start: bool,
        pool_waits: int | None = None,
    ) -> None:
        with self._reads_lock:
            sample_in_hold = in_hold_start or self._in_hold
            containers_ok = bool(raw["containers_ok"])
            self.last_container_read_ok = containers_ok
            if containers_ok:
                self.container_reads_ok += 1
                if sample_in_hold:
                    self.hold_container_reads_ok += 1
            else:
                self.container_reads_failed += 1
                if sample_in_hold:
                    self.hold_container_reads_failed += 1
            if self.pg_container:
                pg_ok = bool(raw["pg_ok"])
                self.last_pg_read_ok = pg_ok
                if pg_ok:
                    self.pg_reads_ok += 1
                    if sample_in_hold:
                        self.hold_pg_reads_ok += 1
                else:
                    self.pg_reads_failed += 1
                    if sample_in_hold:
                        self.hold_pg_reads_failed += 1
            host_ok = bool(raw["host_ok"])
            self.last_host_read_ok = host_ok
            if host_ok:
                self.host_reads_ok += 1
                if sample_in_hold:
                    self.hold_host_reads_ok += 1
            else:
                self.host_reads_failed += 1
                if sample_in_hold:
                    self.hold_host_reads_failed += 1

        self.tracker.record_sample(
            timestamp=self._clock(),
            containers=raw["containers"] or (),
            host_oom_kill=raw["host_oom"],
            host_ram_total_bytes=raw["ram_total"],
            host_ram_used_bytes=raw["ram_used"],
            pg_total_connections=raw["pg_total"],
            pg_active_plus_idle_in_tx=raw["pg_active"],
            clickhouse_pool_wait_timeouts=pool_waits,
            cpu_jiffies=raw["cpu_jiffies"],
        )

    def sample_once(self, *, include_logs: bool = False) -> None:
        with self._reads_lock:
            in_hold_start = self._in_hold
        raw = self._read_sources()
        pool_waits = self._collect_pool_waits() if include_logs else None
        self._commit_sample(raw, in_hold_start=in_hold_start, pool_waits=pool_waits)

    def _sample_final_with_retries(self, *, retries: int) -> None:
        total_attempts = max(0, int(retries)) + 1
        for attempt in range(total_attempts):
            with self._reads_lock:
                in_hold_start = self._in_hold
            raw = self._read_sources()
            if raw["all_ok"] or attempt == total_attempts - 1:
                pool_waits = self._collect_pool_waits()
                self._commit_sample(
                    raw, in_hold_start=in_hold_start, pool_waits=pool_waits
                )
                return
            if self.final_read_retry_sleep > 0:
                time.sleep(self.final_read_retry_sleep)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._run_start_utc = datetime.datetime.now(datetime.UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        self._stop_event.clear()
        self._wake_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                self._wake_event.clear()
                try:
                    self.sample_once(include_logs=False)
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"scale_resources warning: sample failed: {exc}",
                        file=sys.stderr,
                    )
                if self._stop_event.is_set():
                    break
                self._wake_event.wait(self.interval_seconds)

        self._thread = threading.Thread(
            target=_loop, name="scale-resources", daemon=True
        )
        self._thread.start()

    @staticmethod
    def _check_source_coverage(
        label: str,
        *,
        ok: int,
        failed: int,
        hold_ok: int,
        hold_failed: int,
        last_ok: bool | None,
        saw_hold: bool,
        has_data: bool = True,
    ) -> str | None:
        total = ok + failed
        hold_total = hold_ok + hold_failed
        if ok == 0 or not has_data:
            return f"{label} (no successful reads)"
        if last_ok is not True:
            return f"{label} (final sample failed; {ok}/{total} reads ok)"
        if saw_hold and hold_ok == 0:
            return f"{label} (no successful reads during hold; {hold_ok}/{hold_total} hold reads ok)"
        if saw_hold and hold_total > 0 and hold_ok * 5 < hold_total * 4:
            return f"{label} (hold coverage {hold_ok}/{hold_total} below 80%)"
        if total > 0 and ok * 5 < total * 4:
            return f"{label} (overall coverage {ok}/{total} below 80%)"
        return None

    def stop(
        self, *, final_sample: bool = True, require_reads: bool = True
    ) -> dict[str, Any]:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=15.0 if final_sample else 2.0)
            self._thread = None
        if final_sample:
            self._sample_final_with_retries(
                retries=self.final_read_retries if require_reads else 0
            )
            doc = self.tracker.to_resources_dict()
            if require_reads:
                with self._reads_lock:
                    missing: list[str] = []
                    container_err = self._check_source_coverage(
                        "docker container inspect",
                        ok=self.container_reads_ok,
                        failed=self.container_reads_failed,
                        hold_ok=self.hold_container_reads_ok,
                        hold_failed=self.hold_container_reads_failed,
                        last_ok=self.last_container_read_ok,
                        saw_hold=self._saw_hold,
                        has_data=bool(doc.get("containers")),
                    )
                    if container_err:
                        missing.append(container_err)
                    if self.pg_container:
                        pg_err = self._check_source_coverage(
                            "postgres pg_stat_activity",
                            ok=self.pg_reads_ok,
                            failed=self.pg_reads_failed,
                            hold_ok=self.hold_pg_reads_ok,
                            hold_failed=self.hold_pg_reads_failed,
                            last_ok=self.last_pg_read_ok,
                            saw_hold=self._saw_hold,
                        )
                        if pg_err:
                            missing.append(pg_err)
                    host_err = self._check_source_coverage(
                        "host /proc metrics",
                        ok=self.host_reads_ok,
                        failed=self.host_reads_failed,
                        hold_ok=self.hold_host_reads_ok,
                        hold_failed=self.hold_host_reads_failed,
                        last_ok=self.last_host_read_ok,
                        saw_hold=self._saw_hold,
                    )
                    if host_err:
                        missing.append(host_err)
                if missing:
                    raise ResourceCoverageError(
                        "resource sampler failed to read required sources: "
                        + ", ".join(missing),
                        doc,
                    )
                stopped = self.tracker.stopped_long_running()
                if stopped:
                    detail = ", ".join(
                        f"{c['name']}(status={c['status']}, exit_code={c['exit_code']})"
                        for c in stopped
                    )
                    raise ResourceCoverageError(
                        f"long-running service(s) stopped during run: {detail}",
                        doc,
                    )
            return doc
        return self.tracker.to_resources_dict()
