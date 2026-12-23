#!/usr/bin/env python3
"""Scale stack runner orchestrating the 4-phase scale lifecycle and teardown.

Usage:
    python3 load/scale_runner/run_scale.py --journey <j1..j7|smoke> --head <sha> --out <RUN_DIR>
        [--implementation python-django] [--version <ver>] [--seed <int>]

Exit codes:
    0   run completed and drain adapter exited 0 (judge with scale_check.py check)
    3   refused before start or runner error (put-in-progress lock, unsafe target, preflight)
    5   drain adapter could not read a required source (do not run scale_check.py check)
    75  preempted / interrupted (run.json written with outcome=interrupted, exit_code=75)
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from load.locustfiles.common import (
    JOURNEY_SPECS,
    JOURNEYS,
    PhaseSchedule,
    UnsafeTargetError,
    validate_target_url,
)
from load.scale_runner.drain_config import build_drain_config
from load.scale_runner.resources import ResourceSampler

RUN_SCHEMA = "scale-run/1"
EXIT_OK = 0
EXIT_RUNNER_ERROR = 3
EXIT_DRAIN_ERROR = 5
EXIT_INTERRUPTED = 75

DEFAULT_PUT_LOCK_FILE: pathlib.Path | None = None
DEFAULT_ENV_FILE = "e2e/stack/scale.env"
_SAFE_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
COMPOSE_FILES = (
    "docker-compose.distributed.yml",
    "e2e/stack/docker-compose.e2e.yml",
    "e2e/stack/docker-compose.scale.yml",
)
PYTHON_PREFLIGHT_SERVICES = (
    "backend",
    "worker-default",
    "worker-exact-aggregation",
    "worker-tasks-s",
    "worker-tasks-l",
    "worker-tasks-xl",
    "worker-simulation-runner",
    "scale-omega-investigator",
)
SCRATCH_PREFLIGHT_SERVICES = ("agentcc-gateway",)
PREFLIGHT_SERVICES = (*PYTHON_PREFLIGHT_SERVICES, *SCRATCH_PREFLIGHT_SERVICES)

_SENSITIVE_ENV_PREFIXES = ("AWS_", "GOOGLE_")
_SENSITIVE_ENV_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET")
_ALLOWED_GATEWAY_SENSITIVE_ENV = frozenset(
    {
        "AGENTCC_INTERNAL_API_KEY",
        "AGENTCC_WEBHOOK_SECRET",
        "AGENTCC_ADMIN_TOKEN",
        "AGENTCC_CONTROL_PLANE_TOKEN",
        "AGENTCC_MCP_DJANGO_SECRET",
        "AGENTCC_HARNESS_API_KEY",
    }
)


def audit_env_keys(
    env_entries: Sequence[str],
    *,
    allowed: frozenset[str] = _ALLOWED_GATEWAY_SENSITIVE_ENV,
) -> list[str]:
    """Return unapproved non-empty sensitive env var names without logging values."""
    bad: list[str] = []
    for entry in env_entries:
        raw = str(entry)
        if "=" in raw:
            name, value = raw.split("=", 1)
            if not value.strip():
                continue
        else:
            name = raw
        name = name.strip()
        if not name or name in allowed:
            continue
        upper = name.upper()
        if upper.startswith(_SENSITIVE_ENV_PREFIXES) or upper.endswith(
            _SENSITIVE_ENV_SUFFIXES
        ):
            bad.append(name)
    return sorted(set(bad))


JOURNEY_LOCUSTFILES: dict[str, str] = {
    "j1": "load/locustfiles/j1_sandbox_queuing.py",
    "j2": "load/locustfiles/j2_epoch_fanout.py",
    "j3": "load/locustfiles/j3_scenario_generation.py",
    "j4": "load/locustfiles/j4_debug_and_error_feed.py",
    "j5": "load/locustfiles/j5_auth_list_polling.py",
    "j6": "load/locustfiles/j6_gateway_and_tracer.py",
    "j7": "load/locustfiles/j7_rl_trainer_sessions.py",
    "smoke": "load/locustfiles/smoke.py",
}


class RunnerRefusedError(RuntimeError):
    """Raised when pre-start safety checks refuse the run."""


class PreemptedError(RuntimeError):
    """Raised when SIGTERM/SIGINT interrupts the scale run."""


@dataclasses.dataclass
class CmdResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def _write_json_atomic(path: pathlib.Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    tmp.replace(path)


def build_compose_base_argv(
    *,
    repo_root: pathlib.Path,
    compose_project: str,
    env_file: str = DEFAULT_ENV_FILE,
) -> list[str]:
    """Build ``docker compose`` base argv pinned strictly to ``scale.env``."""
    if not _SAFE_PROJECT_RE.fullmatch(compose_project):
        raise RunnerRefusedError(f"invalid compose project name: {compose_project!r}")
    env_path = pathlib.Path(env_file)
    if env_path.is_absolute() or ".." in env_path.parts:
        raise RunnerRefusedError(
            f"env_file must be a repo-relative path without '..': {env_file!r}"
        )
    resolved_root = repo_root.resolve()
    resolved_env = (resolved_root / env_path).resolve()
    try:
        resolved_env.relative_to(resolved_root)
    except ValueError as exc:
        raise RunnerRefusedError(f"env_file escapes repo_root: {env_file!r}") from exc
    argv = [
        "docker",
        "compose",
        "-p",
        compose_project,
        "--env-file",
        str(repo_root / env_path),
    ]
    for rel in COMPOSE_FILES:
        argv.extend(["-f", str(repo_root / rel)])
    return argv


def build_run_json(
    *,
    journey: str,
    run_id: str,
    head: str,
    implementation: str,
    version: str,
    outcome: str,
    exit_code: int,
    intentional_failures: int,
    phases: Mapping[str, Any],
) -> dict[str, Any]:
    mode = "smoke" if journey == "smoke" else "full"
    return {
        "schema": RUN_SCHEMA,
        "journey": journey,
        "mode": mode,
        "run_id": run_id,
        "head": head,
        "implementation": implementation,
        "version": version,
        "outcome": outcome,
        "exit_code": int(exit_code),
        "intentional_failures": max(0, int(intentional_failures)),
        "phases": dict(phases),
    }


def _host_user_flags(*, allow_root: bool = True) -> list[str]:
    if hasattr(os, "getuid") and hasattr(os, "getgid"):
        uid = os.getuid()
        if uid == 0 and not allow_root:
            return []
        return ["--user", f"{uid}:{os.getgid()}", "-e", "HOME=/tmp"]
    return []


def build_locust_docker_argv(
    *,
    container_name: str,
    network: str,
    image: str,
    journey: str,
    target_url: str,
    gateway_url: str,
    collector_url: str,
    run_dir: pathlib.Path,
    work_dir: pathlib.Path,
    seed: int,
) -> list[str]:
    locustfile = JOURNEY_LOCUSTFILES[journey]
    argv = [
        "docker",
        "run",
        "--rm",
        "--name",
        container_name,
        *_host_user_flags(),
        "--cpuset-cpus=6",
        "--cpus=1.0",
        "--network",
        network,
        "-v",
        f"{run_dir.resolve()}:/out",
        "-v",
        f"{work_dir.resolve()}:/work:rw",
        "-e",
        f"SCALE_TARGET_URL={target_url}",
        "-e",
        f"SCALE_GATEWAY_URL={gateway_url}",
        "-e",
        f"SCALE_COLLECTOR_URL={collector_url}",
        "-e",
        "SCALE_SEED_MANIFEST=/work/seed-manifest.json",
        "-e",
        "SCALE_LOAD_OUT=/out/load.json",
        "-e",
        "SCALE_HANDOFF_OUT=/work/load-handoff.json",
        "-e",
        f"SCALE_SEED={seed}",
    ]
    for env_key in (
        "SCALE_WARMUP_SECONDS",
        "SCALE_RAMP_STEP_SECONDS",
        "SCALE_HOLD_SECONDS",
        "SCALE_BURST_SECONDS",
    ):
        if os.getenv(env_key):
            argv.extend(["-e", f"{env_key}={os.environ[env_key]}"])
    argv.extend(
        [
            image,
            "-f",
            f"/opt/scale/{locustfile}",
            "--headless",
            "--only-summary",
            "--exit-code-on-error",
            "0",
            "--stop-timeout",
            "30",
            "--host",
            target_url,
        ]
    )
    return argv


def build_probe_docker_argv(
    *,
    container_name: str,
    network: str,
    image: str,
    journey: str,
    frontend_url: str,
    run_dir: pathlib.Path,
    work_dir: pathlib.Path,
    duration_seconds: int,
) -> list[str]:
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        container_name,
        *_host_user_flags(allow_root=False),
        "--cpuset-cpus=7",
        "--cpus=1.0",
        "--memory=2g",
        "--shm-size=512m",
        "--network",
        network,
        "-v",
        f"{run_dir.resolve()}:/out",
        "-v",
        f"{work_dir.resolve()}:/work:ro",
        image,
        "--journey",
        journey,
        "--base-url",
        frontend_url,
        "--storage-state",
        "/work/storage-state.json",
        "--manifest",
        "/work/seed-manifest.json",
        "--duration-seconds",
        str(max(10, duration_seconds)),
        "--out",
        "/out/probes.json",
    ]


def _default_exec(
    argv: Sequence[str],
    *,
    cwd: pathlib.Path | None = None,
    timeout: float | None = None,
) -> CmdResult:
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return CmdResult(proc.returncode, proc.stdout, proc.stderr)
    except subprocess.TimeoutExpired as exc:
        out_s = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else str(exc.stdout or "")
        )
        err_s = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else str(exc.stderr or "command timed out")
        )
        return CmdResult(124, out_s, err_s)
    except OSError as exc:
        return CmdResult(127, "", str(exc))


@dataclasses.dataclass
class RunnerConfig:
    journey: str
    head: str
    out_dir: pathlib.Path
    implementation: str = "python-django"
    version: str = ""
    seed: int = 42
    run_id: str = ""
    compose_project: str = ""
    env_file: str = DEFAULT_ENV_FILE
    put_lock_file: pathlib.Path | None = DEFAULT_PUT_LOCK_FILE
    target_url: str = "http://backend:8000"
    frontend_url: str = "http://frontend:3000"
    gateway_url: str = "http://agentcc-gateway:8080"
    collector_url: str = "http://fi-collector:4318"
    collector_admin_url: str = "http://fi-collector:9464"
    daytona_url: str = "http://mock-daytona:8080"
    locust_image: str = "futureagi-scale-locust:latest"
    probe_image: str = "futureagi-scale-probe:latest"
    pg_user: str = "futureagi"
    pg_db: str = "futureagi"
    skip_probes: bool = False
    repo_root: pathlib.Path = REPO_ROOT


def _resolve_container_name(
    exec_fn: Callable[..., CmdResult],
    compose_base: Sequence[str],
    service: str,
    fallback: str,
) -> str:
    res = exec_fn([*compose_base, "ps", "-q", service], timeout=15.0)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip().splitlines()[0].strip()
    return fallback


def capture_diagnostics(
    *,
    exec_fn: Callable[..., CmdResult],
    compose_base: Sequence[str],
    out_dir: pathlib.Path,
    reason: str,
) -> pathlib.Path:
    """Capture bounded compose status and container log tails before stack teardown."""
    diag_dir = out_dir / "diagnostics"
    diag_dir.mkdir(parents=True, exist_ok=True)
    (diag_dir / "reason.txt").write_text(f"{reason}\n", encoding="utf-8")

    ps_res = exec_fn([*compose_base, "ps", "-a"], timeout=20.0)
    (diag_dir / "compose-ps.txt").write_text(
        ps_res.stdout + (f"\n--- stderr ---\n{ps_res.stderr}" if ps_res.stderr else ""),
        encoding="utf-8",
    )

    logs_res = exec_fn(
        [*compose_base, "logs", "--no-color", "--tail=200"], timeout=30.0
    )
    (diag_dir / "compose-logs-tail.txt").write_text(
        logs_res.stdout[-512_000:]
        + (f"\n--- stderr ---\n{logs_res.stderr[-64_000:]}" if logs_res.stderr else ""),
        encoding="utf-8",
    )
    return diag_dir


def _needs_diagnostics_from_drain(drain_path: pathlib.Path) -> tuple[bool, str]:
    if not drain_path.is_file():
        return True, "drain.json missing after drain"
    try:
        data = json.loads(drain_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True, "drain.json unreadable"
    timed_out = bool((data.get("details") or {}).get("timed_out", False))
    in_flight = int(data.get("in_flight", 0) or 0)
    if timed_out or in_flight > 0:
        return True, f"drain incomplete (timed_out={timed_out}, in_flight={in_flight})"
    return False, ""


def _read_intentional_failures(handoff_path: pathlib.Path) -> int:
    if not handoff_path.is_file():
        return 0
    try:
        data = json.loads(handoff_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    value = data.get("intentional_failures", 0) if isinstance(data, Mapping) else 0
    return (
        max(0, int(value))
        if isinstance(value, int) and not isinstance(value, bool)
        else 0
    )


class ScaleRunner:
    """Executes one complete, isolated scale journey run."""

    def __init__(
        self,
        config: RunnerConfig,
        *,
        exec_fn: Callable[..., CmdResult] | None = None,
        sampler_factory: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        install_signals: bool = True,
    ) -> None:
        self.config = config
        self.exec_fn = exec_fn or _default_exec
        self.sampler_factory = sampler_factory or ResourceSampler
        self.sleep_fn = sleep_fn or time.sleep
        self.install_signals = install_signals
        self.preempted = threading.Event()
        self.run_id = (
            config.run_id
            or f"{config.journey}-{datetime.datetime.now(datetime.UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
        )
        self.compose_project = (
            config.compose_project or f"futureagi-scale-{config.journey}"
        )
        self.compose_base: list[str] = []
        self.locust_container = f"{self.compose_project}-locust"
        self.probe_container = f"{self.compose_project}-probe"
        self.preflight_container = f"{self.compose_project}-preflight"

    def _check_preempted(self) -> None:
        if self.preempted.is_set():
            raise PreemptedError("scale run interrupted by signal")

    def _validate_preconditions(self) -> None:
        if self.config.journey not in JOURNEYS:
            raise RunnerRefusedError(f"unknown journey: {self.config.journey!r}")
        self.compose_base = build_compose_base_argv(
            repo_root=self.config.repo_root,
            compose_project=self.compose_project,
            env_file=self.config.env_file,
        )
        if self.config.put_lock_file is not None and self.config.put_lock_file.exists():
            raise RunnerRefusedError(
                f"refusing scale run while {self.config.put_lock_file} exists"
            )
        for label, url in (
            ("target_url", self.config.target_url),
            ("frontend_url", self.config.frontend_url),
            ("gateway_url", self.config.gateway_url),
            ("collector_url", self.config.collector_url),
            ("collector_admin_url", self.config.collector_admin_url),
            ("daytona_url", self.config.daytona_url),
        ):
            try:
                validate_target_url(url)
            except UnsafeTargetError as exc:
                raise RunnerRefusedError(f"{label}: {exc}") from exc

    def _install_signal_handlers(self) -> dict[int, Any]:
        previous: dict[int, Any] = {}
        if not self.install_signals:
            return previous

        def _handle(signum: int, _frame: Any) -> None:
            if self.preempted.is_set():
                return
            self.preempted.set()
            raise PreemptedError(f"interrupted by signal {signum}")

        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle)
        return previous

    def _restore_signal_handlers(self, previous: Mapping[int, Any]) -> None:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    def _write_interrupted_run(self, schedule: PhaseSchedule) -> None:
        _write_json_atomic(
            self.config.out_dir / "run.json",
            build_run_json(
                journey=self.config.journey,
                run_id=self.run_id,
                head=self.config.head,
                implementation=self.config.implementation,
                version=self.config.version or self.config.head,
                outcome="interrupted",
                exit_code=EXIT_INTERRUPTED,
                intentional_failures=0,
                phases=schedule.phases_metadata(),
            ),
        )

    def _teardown_stack(self) -> None:
        for name in (
            self.locust_container,
            self.probe_container,
            self.preflight_container,
        ):
            self.exec_fn(["docker", "rm", "-f", name], timeout=15.0)
        self.exec_fn(
            [*self.compose_base, "down", "-v", "--remove-orphans"],
            timeout=180.0,
        )

    def _run_preflights(self) -> None:
        preflight_script = (
            self.config.repo_root / "e2e" / "stack" / "scale" / "preflight.py"
        )
        if not preflight_script.is_file():
            raise RunnerRefusedError(
                f"missing container preflight script: {preflight_script}"
            )
        for service in PYTHON_PREFLIGHT_SERVICES:
            self._check_preempted()
            container = _resolve_container_name(
                self.exec_fn, self.compose_base, service, ""
            )
            if not container:
                raise RunnerRefusedError(
                    f"preflight failed: service {service!r} is not running"
                )
            res = self.exec_fn(
                [
                    "docker",
                    "exec",
                    container,
                    "python3",
                    "/srv/scale/preflight.py",
                ],
                timeout=30.0,
            )
            if res.returncode != 0:
                raise RunnerRefusedError(
                    f"container preflight failed in {service}: {res.stderr.strip() or res.stdout.strip()}"
                )
        # Scratch-based services (agentcc-gateway) ship no Python runtime; inspect
        # env var names and run preflight.py in the container's shared network namespace.
        for service in SCRATCH_PREFLIGHT_SERVICES:
            self._check_preempted()
            container = _resolve_container_name(
                self.exec_fn, self.compose_base, service, ""
            )
            if not container:
                raise RunnerRefusedError(
                    f"preflight failed: service {service!r} is not running"
                )
            env_res = self.exec_fn(
                ["docker", "inspect", "--format", "{{json .Config.Env}}", container],
                timeout=15.0,
            )
            if env_res.returncode != 0:
                raise RunnerRefusedError(f"preflight env inspect failed for {service}")
            try:
                env_entries = json.loads(env_res.stdout or "[]")
            except ValueError as exc:
                raise RunnerRefusedError(
                    f"preflight env inspect returned invalid JSON for {service}"
                ) from exc
            disallowed = audit_env_keys(
                env_entries if isinstance(env_entries, list) else []
            )
            if disallowed:
                raise RunnerRefusedError(
                    f"preflight failed in {service}: unapproved env keys {', '.join(disallowed)}"
                )
            egress_res = self.exec_fn(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--name",
                    self.preflight_container,
                    "--network",
                    f"container:{container}",
                    "--entrypoint",
                    "python3",
                    "-v",
                    f"{preflight_script.resolve()}:/srv/scale/preflight.py:ro",
                    self.config.locust_image,
                    "/srv/scale/preflight.py",
                ],
                timeout=30.0,
            )
            if egress_res.returncode != 0:
                raise RunnerRefusedError(
                    f"container preflight failed in {service}: {egress_res.stderr.strip() or egress_res.stdout.strip()}"
                )

    def _run_seed_adapter(
        self, backend_container: str, work_dir: pathlib.Path
    ) -> list[str]:
        spec = JOURNEY_SPECS[self.config.journey]
        seed_src = self.config.repo_root / "load" / "scale_runner" / "seed_adapter.py"
        copy_res = self.exec_fn(
            [
                "docker",
                "cp",
                str(seed_src),
                f"{backend_container}:/tmp/scale_seed_adapter.py",
            ],
            timeout=30.0,
        )
        if copy_res.returncode != 0:
            raise RunnerRefusedError(
                f"failed to copy seed_adapter into backend: {copy_res.stderr}"
            )
        seed_res = self.exec_fn(
            [
                "docker",
                "exec",
                backend_container,
                "python3",
                "/tmp/scale_seed_adapter.py",
                "--journey",
                self.config.journey,
                "--orgs",
                str(spec.orgs),
                "--seed",
                str(self.config.seed),
                "--out",
                "/tmp/seed-manifest.json",
                "--storage-state",
                "/tmp/storage-state.json",
                "--frontend-origin",
                self.config.frontend_url,
            ],
            timeout=180.0,
        )
        if seed_res.returncode != 0:
            raise RunnerRefusedError(f"seed_adapter failed: {seed_res.stderr.strip()}")
        for container_path, host_name in (
            ("/tmp/seed-manifest.json", "seed-manifest.json"),
            ("/tmp/storage-state.json", "storage-state.json"),
        ):
            cp_out = self.exec_fn(
                [
                    "docker",
                    "cp",
                    f"{backend_container}:{container_path}",
                    str(work_dir / host_name),
                ],
                timeout=30.0,
            )
            if cp_out.returncode != 0:
                raise RunnerRefusedError(f"failed to fetch {host_name} from backend")
        manifest = json.loads(
            (work_dir / "seed-manifest.json").read_text(encoding="utf-8")
        )
        org_ids = manifest.get("org_ids") or [
            o["organization_id"] for o in manifest.get("orgs", [])
        ]
        if not org_ids:
            raise RunnerRefusedError("seed manifest produced zero organization ids")
        return [str(o) for o in org_ids]

    def run(self) -> int:
        try:
            self._validate_preconditions()
        except RunnerRefusedError as exc:
            print(f"scale_runner refused: {exc}", file=sys.stderr)
            return EXIT_RUNNER_ERROR

        schedule = PhaseSchedule.from_env(self.config.journey)
        out_dir = self.config.out_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        work_tmp = tempfile.TemporaryDirectory(prefix="scale-runner-")
        work_root = pathlib.Path(work_tmp.name)
        os.chmod(work_root, 0o700)
        is_root = hasattr(os, "getuid") and os.getuid() == 0
        probe_needs_root_bridge = is_root and not self.config.skip_probes
        work_dir = work_root / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(work_dir, 0o755 if probe_needs_root_bridge else 0o700)
        probe_out_dir = out_dir
        if probe_needs_root_bridge:
            probe_out_dir = work_root / "probe-out"
            probe_out_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(probe_out_dir, 0o1777)

        prev_signals = self._install_signal_handlers()
        stack_started = False
        sampler: Any = None
        hold_timer_stop = threading.Event()
        hold_end_timer: threading.Timer | None = None
        probe_thread: threading.Thread | None = None
        exit_code = EXIT_OK
        diag_reason: str | None = None

        try:
            self._check_preempted()
            stack_started = True
            up_res = self.exec_fn(
                [*self.compose_base, "up", "-d", "--wait"],
                cwd=self.config.repo_root,
                timeout=600.0,
            )
            if up_res.returncode != 0:
                diag_reason = f"docker compose up failed (rc={up_res.returncode})"
                print(f"scale_runner: {diag_reason}", file=sys.stderr)
                return EXIT_RUNNER_ERROR

            self._run_preflights()

            backend_container = _resolve_container_name(
                self.exec_fn,
                self.compose_base,
                "backend",
                f"{self.compose_project}-backend-1",
            )
            pg_container = _resolve_container_name(
                self.exec_fn,
                self.compose_base,
                "postgres",
                f"{self.compose_project}-postgres-1",
            )
            pgbouncer_container = _resolve_container_name(
                self.exec_fn,
                self.compose_base,
                "pgbouncer",
                "",
            )
            kafka_container = _resolve_container_name(
                self.exec_fn,
                self.compose_base,
                "property-catalog-kafka",
                f"{self.compose_project}-property-catalog-kafka-1",
            )
            sim_runner_container = _resolve_container_name(
                self.exec_fn,
                self.compose_base,
                "worker-simulation-runner",
                backend_container,
            )

            org_ids = self._run_seed_adapter(backend_container, work_dir)
            if probe_needs_root_bridge:
                for fname in ("seed-manifest.json", "storage-state.json"):
                    fpath = work_dir / fname
                    if fpath.is_file():
                        os.chmod(fpath, 0o644)

            sampler = self.sampler_factory(
                compose_project=self.compose_project,
                pg_container=pg_container,
                pg_user=self.config.pg_user,
                pg_db=self.config.pg_db,
                backend_container=backend_container,
                pgbouncer_container=pgbouncer_container or None,
            )
            sampler.start()

            network = f"{self.compose_project}_default"
            locust_argv = build_locust_docker_argv(
                container_name=self.locust_container,
                network=network,
                image=self.config.locust_image,
                journey=self.config.journey,
                target_url=self.config.target_url,
                gateway_url=self.config.gateway_url,
                collector_url=self.config.collector_url,
                run_dir=out_dir,
                work_dir=work_dir,
                seed=self.config.seed,
            )
            probe_argv = build_probe_docker_argv(
                container_name=self.probe_container,
                network=network,
                image=self.config.probe_image,
                journey=self.config.journey,
                frontend_url=self.config.frontend_url,
                run_dir=probe_out_dir,
                work_dir=work_dir,
                duration_seconds=max(10, schedule.hold_seconds - 10),
            )

            probe_errors: list[str] = []

            active_sampler = sampler

            def _hold_coordinator() -> None:
                nonlocal hold_end_timer
                if hold_timer_stop.wait(schedule.hold_start_seconds):
                    return
                if self.preempted.is_set() or hold_timer_stop.is_set():
                    return
                active_sampler.set_in_hold(True)
                timer = threading.Timer(
                    float(schedule.hold_seconds),
                    active_sampler.set_in_hold,
                    args=(False,),
                )
                timer.daemon = True
                hold_end_timer = timer
                timer.start()
                if not self.config.skip_probes:
                    probe_res = self.exec_fn(
                        probe_argv, timeout=float(schedule.hold_seconds + 30)
                    )
                    if probe_res.returncode != 0:
                        probe_errors.append(
                            f"probe exited {probe_res.returncode}: {probe_res.stderr.strip()}"
                        )

            probe_thread = threading.Thread(
                target=_hold_coordinator, name="scale-hold-coordinator", daemon=True
            )
            probe_thread.start()

            self._check_preempted()
            locust_res = self.exec_fn(
                locust_argv, timeout=float(schedule.total_seconds + 180)
            )
            hold_timer_stop.set()
            if hold_end_timer is not None:
                hold_end_timer.cancel()
            if probe_thread is not None:
                probe_thread.join(timeout=60.0)
                probe_thread = None
            if hold_end_timer is not None:
                hold_end_timer.cancel()
            active_sampler.set_in_hold(False)
            if probe_needs_root_bridge:
                staged_probes = probe_out_dir / "probes.json"
                if staged_probes.is_symlink():
                    probe_errors.append("refused symlinked staged probes.json")
                elif staged_probes.is_file():
                    try:
                        parsed_probes = json.loads(
                            staged_probes.read_text(encoding="utf-8")
                        )
                        if not isinstance(parsed_probes, Mapping):
                            raise TypeError("probes.json root must be a JSON object")
                        _write_json_atomic(out_dir / "probes.json", parsed_probes)
                    except (OSError, TypeError, ValueError) as exc:
                        probe_errors.append(
                            f"failed to stage probes.json: {type(exc).__name__}: {exc}"
                        )

            if probe_errors:
                diag_dir = out_dir / "diagnostics"
                diag_dir.mkdir(parents=True, exist_ok=True)
                (diag_dir / "probe-warning.txt").write_text(
                    "\n".join(probe_errors) + "\n", encoding="utf-8"
                )

            if locust_res.returncode != 0:
                diag_reason = f"locust exited {locust_res.returncode}"
                print(f"scale_runner: {diag_reason}", file=sys.stderr)
                return EXIT_RUNNER_ERROR

            if not (out_dir / "load.json").is_file():
                diag_reason = "locust exited 0 without writing load.json"
                print(f"scale_runner: {diag_reason}", file=sys.stderr)
                return EXIT_RUNNER_ERROR

            self._check_preempted()
            drain_cfg = build_drain_config(
                self.config.journey,
                org_ids,
                pg_container=pg_container,
                backend_container=backend_container,
                kafka_container=kafka_container,
                simulation_runner_container=sim_runner_container,
                pg_user=self.config.pg_user,
                pg_db=self.config.pg_db,
                daytona_url=self.config.daytona_url,
                gateway_url=self.config.gateway_url,
                collector_admin_url=self.config.collector_admin_url,
            )
            drain_cfg_path = work_dir / "drain-config.json"
            _write_json_atomic(drain_cfg_path, drain_cfg)

            drain_out_path = out_dir / "drain.json"
            drain_res = self.exec_fn(
                [
                    sys.executable,
                    str(
                        self.config.repo_root
                        / "load"
                        / "scale_check"
                        / "scale_check.py"
                    ),
                    "drain",
                    "--journey",
                    self.config.journey,
                    "--config",
                    str(drain_cfg_path),
                    "--out",
                    str(drain_out_path),
                ],
                cwd=self.config.repo_root,
                timeout=420.0,
            )

            resources_payload = sampler.stop()
            sampler = None
            _write_json_atomic(out_dir / "resources.json", resources_payload)

            if drain_res.returncode == EXIT_DRAIN_ERROR:
                diag_reason = f"drain adapter exited 5: {drain_res.stderr.strip()}"
                print(
                    drain_res.stderr.strip() or "drain adapter failed", file=sys.stderr
                )
                return EXIT_DRAIN_ERROR
            if drain_res.returncode != 0:
                diag_reason = f"drain exited {drain_res.returncode}"
                print(drain_res.stderr.strip() or diag_reason, file=sys.stderr)
                return EXIT_RUNNER_ERROR

            needs_diag, drain_diag_reason = _needs_diagnostics_from_drain(
                drain_out_path
            )
            if needs_diag:
                diag_reason = drain_diag_reason

            intentional_failures = _read_intentional_failures(
                work_dir / "load-handoff.json"
            )
            _write_json_atomic(
                out_dir / "run.json",
                build_run_json(
                    journey=self.config.journey,
                    run_id=self.run_id,
                    head=self.config.head,
                    implementation=self.config.implementation,
                    version=self.config.version or self.config.head,
                    outcome="completed",
                    exit_code=EXIT_OK,
                    intentional_failures=intentional_failures,
                    phases=schedule.phases_metadata(),
                ),
            )
            exit_code = EXIT_OK
            return exit_code

        except PreemptedError:
            self._write_interrupted_run(schedule)
            exit_code = EXIT_INTERRUPTED
            return EXIT_INTERRUPTED
        except RunnerRefusedError as exc:
            diag_reason = str(exc)
            print(f"scale_runner refused: {exc}", file=sys.stderr)
            exit_code = EXIT_RUNNER_ERROR
            return EXIT_RUNNER_ERROR
        except Exception as exc:  # noqa: BLE001
            diag_reason = f"unhandled error: {type(exc).__name__}: {exc}"
            print(f"scale_runner error: {diag_reason}", file=sys.stderr)
            exit_code = EXIT_RUNNER_ERROR
            return EXIT_RUNNER_ERROR
        finally:
            hold_timer_stop.set()
            if hold_end_timer is not None:
                hold_end_timer.cancel()
            if sampler is not None:
                try:
                    sampler.stop(final_sample=not self.preempted.is_set())
                except TypeError:
                    sampler.stop()
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"scale_runner warning: sampler stop failed: {exc}",
                        file=sys.stderr,
                    )
            if stack_started:
                if diag_reason is not None and not self.preempted.is_set():
                    try:
                        capture_diagnostics(
                            exec_fn=self.exec_fn,
                            compose_base=self.compose_base,
                            out_dir=out_dir,
                            reason=diag_reason,
                        )
                    except Exception as exc:  # noqa: BLE001
                        print(
                            f"scale_runner warning: diagnostics capture failed: {exc}",
                            file=sys.stderr,
                        )
                self._teardown_stack()
            if probe_thread is not None:
                probe_thread.join(timeout=5.0)
            work_tmp.cleanup()
            self._restore_signal_handlers(prev_signals)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Run one isolated scale journey and drain check."
    )
    ap.add_argument("--journey", required=True, choices=list(JOURNEYS))
    ap.add_argument("--head", required=True, help="Git commit SHA under test")
    ap.add_argument("--out", required=True, help="Output RUN_DIR for bundle JSON files")
    ap.add_argument("--implementation", default="python-django")
    ap.add_argument("--version", default="")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--compose-project", default="")
    ap.add_argument("--env-file", default=DEFAULT_ENV_FILE)
    ap.add_argument(
        "--put-lock-file",
        default=os.getenv("SCALE_E2E_PUT_LOCK_FILE", ""),
    )
    ap.add_argument("--target-url", default="http://backend:8000")
    ap.add_argument("--frontend-url", default="http://frontend:3000")
    ap.add_argument("--gateway-url", default="http://agentcc-gateway:8080")
    ap.add_argument("--collector-url", default="http://fi-collector:4318")
    ap.add_argument("--collector-admin-url", default="http://fi-collector:9464")
    ap.add_argument("--daytona-url", default="http://mock-daytona:8080")
    ap.add_argument("--locust-image", default="futureagi-scale-locust:latest")
    ap.add_argument("--probe-image", default="futureagi-scale-probe:latest")
    ap.add_argument("--skip-probes", action="store_true")
    return ap.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    cfg = RunnerConfig(
        journey=args.journey,
        head=args.head,
        out_dir=pathlib.Path(args.out),
        implementation=args.implementation,
        version=args.version or args.head,
        seed=args.seed,
        run_id=args.run_id,
        compose_project=args.compose_project,
        env_file=args.env_file,
        put_lock_file=(
            pathlib.Path(args.put_lock_file).expanduser()
            if str(args.put_lock_file).strip()
            else None
        ),
        target_url=args.target_url,
        frontend_url=args.frontend_url,
        gateway_url=args.gateway_url,
        collector_url=args.collector_url,
        collector_admin_url=args.collector_admin_url,
        daytona_url=args.daytona_url,
        locust_image=args.locust_image,
        probe_image=args.probe_image,
        skip_probes=args.skip_probes,
    )
    return ScaleRunner(cfg).run()


if __name__ == "__main__":
    sys.exit(main())
