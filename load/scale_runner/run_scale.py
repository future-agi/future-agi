#!/usr/bin/env python3
"""Scale stack runner orchestrating the 4-phase scale lifecycle and teardown.

Usage:
    python3 load/scale_runner/run_scale.py --journey <j1..j7|smoke> --head <sha> --out <RUN_DIR>
        [--implementation python-django] [--version <ver>] [--seed <int>]

Exit codes:
    0   run completed and drain adapter exited 0 (judge with scale_check.py check)
    3   refused before start or runner error (put-in-progress lock, unsafe target, preflight)
    5   drain adapter could not read a required source (run.json written with outcome=failed, exit_code=5)
    75  preempted / interrupted (run.json written with outcome=interrupted, exit_code=75)
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import fcntl
import json
import os
import pathlib
import re
import secrets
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
from load.scale_runner.resources import ResourceCoverageError, ResourceSampler

RUN_SCHEMA = "scale-run/1"
EXIT_OK = 0
EXIT_RUNNER_ERROR = 3
EXIT_DRAIN_ERROR = 5
EXIT_INTERRUPTED = 75
COMPOSE_UP_WAIT_TIMEOUT_SECONDS = 1200
COMPOSE_UP_TIMEOUT_SECONDS = float(COMPOSE_UP_WAIT_TIMEOUT_SECONDS + 30)
# Exceeds worker-simulation-runner's 330s stop_grace_period so a stuck worker
# reaches Docker's SIGKILL and volumes/networks still clean up.
COMPOSE_DOWN_TIMEOUT_SECONDS = 420.0

DEFAULT_PUT_LOCK_FILE: pathlib.Path | None = None
DEFAULT_SCALE_LOCK_FILE = (
    pathlib.Path(tempfile.gettempdir()) / "futureagi-scale-runner.lock"
)
DEFAULT_ENV_FILE = "e2e/stack/scale.env"
SCALE_PROJECT_PREFIX = "futureagi-scale-"
_SAFE_PROJECT_RE = re.compile(r"^futureagi-scale-[A-Za-z0-9][A-Za-z0-9_.-]*$")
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
    "worker-trace-ingestion",
    "worker-agent-compass",
    "worker-sql-workbench",
    "worker-simulation-runner",
    "worker-webhooks",
    "scale-omega-investigator",
)
SCRATCH_PREFLIGHT_SERVICES = ("agentcc-gateway",)
PREFLIGHT_SERVICES = (*PYTHON_PREFLIGHT_SERVICES, *SCRATCH_PREFLIGHT_SERVICES)

_SAFE_SUBPROCESS_ENV_KEYS = frozenset(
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
_SAFE_SUBPROCESS_SCALE_PREFIXES = (
    "SCALE_WARMUP_",
    "SCALE_RAMP_",
    "SCALE_HOLD_",
    "SCALE_BURST_",
    "SCALE_J1_",
    "SCALE_J7_",
    "SCALE_SMOKE_",
)
_DIAG_REDACT_PATTERNS = (
    (re.compile(r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (
        re.compile(r"(?i)(X-(?:Api|Secret)-Key\s*:\s*)[^\s\"']+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(\b[A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PEPPER)\s*=\s*)(?:'[^']*'|\"[^\"]*\"|\S+)"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"\b(?:sk-(?:proj-|ant-|live-)?[A-Za-z0-9_-]{16,}|sk_(?:live|test)_[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{30,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|fagi_ep_[A-Za-z0-9_-]+|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
        ),
        "[REDACTED]",
    ),
)


def build_safe_subprocess_env(
    source_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a minimal allowlisted environment for docker and compose subprocesses."""
    src = os.environ if source_env is None else source_env
    safe: dict[str, str] = {}
    for key, value in src.items():
        if key in _SAFE_SUBPROCESS_ENV_KEYS or any(
            key.startswith(prefix) for prefix in _SAFE_SUBPROCESS_SCALE_PREFIXES
        ):
            safe[key] = value
    return safe


def redact_diagnostics_text(text: str) -> str:
    """Scrub bearer tokens, API keys, passwords, and JWTs from saved diagnostics."""
    out = text
    for pattern, repl in _DIAG_REDACT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


_SENSITIVE_ENV_PREFIXES = ("AWS_", "GOOGLE_")
_SENSITIVE_ENV_SUFFIXES = (
    "_API_KEY",
    "_TOKEN",
    "_SECRET",
    "_PASSWORD",
    "_PASS",
    "_DSN",
    "_PEPPER",
    "_ENCRYPTION_KEY",
    "_ENCRYPTION_KEYS",
    "_LICENSE_KEY",
)
_SENSITIVE_ENV_EXACT = frozenset(
    {
        "SECRET_KEY",
        "DATABASE_URL",
        "SENTRY_DSN",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    }
)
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
        if (
            upper in _SENSITIVE_ENV_EXACT
            or upper.startswith(_SENSITIVE_ENV_PREFIXES)
            or upper.endswith(_SENSITIVE_ENV_SUFFIXES)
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


def _write_ephemeral_tokens_file(work_dir: pathlib.Path) -> pathlib.Path:
    """Write per-run ephemeral admin/pepper tokens outside git with mode 0600."""
    tokens_path = work_dir / "tokens.env"
    gw_token = f"scale-gw-{secrets.token_hex(16)}"
    pepper = f"scale-pep-{secrets.token_hex(16)}"
    col_token = f"scale-col-{secrets.token_hex(16)}"
    content = (
        f"AGENTCC_ADMIN_TOKEN={gw_token}\n"
        f"AGENTCC_CONTROL_PLANE_TOKEN={gw_token}\n"
        f"FI_API_SECRET_PEPPER={pepper}\n"
        f"FI_COLLECTOR_ADMIN_TOKEN={col_token}\n"
    )
    fd = os.open(tokens_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    os.chmod(tokens_path, 0o600)
    return tokens_path


def build_compose_base_argv(
    *,
    repo_root: pathlib.Path,
    compose_project: str,
    env_file: str = DEFAULT_ENV_FILE,
    tokens_file: pathlib.Path | None = None,
) -> list[str]:
    """Build ``docker compose`` base argv pinned strictly to ``scale.env``."""
    if not _SAFE_PROJECT_RE.fullmatch(compose_project):
        raise RunnerRefusedError(
            f"compose_project must start with {SCALE_PROJECT_PREFIX!r}: {compose_project!r}"
        )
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
    if tokens_file is not None:
        argv.extend(["--env-file", str(tokens_file)])
    for rel in COMPOSE_FILES:
        argv.extend(["-f", str(repo_root / rel)])
    return argv


def _sanitize_run_reason(text: str, *, max_chars: int = 500) -> str:
    redacted = redact_diagnostics_text(text)
    single_line = " ".join(redacted.split())
    if len(single_line) > max_chars:
        return single_line[: max_chars - 3].rstrip() + "..."
    return single_line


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
    images: Mapping[str, str] | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    mode = "smoke" if journey == "smoke" else "full"
    payload: dict[str, Any] = {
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
    if images is not None:
        payload["images"] = dict(images)
    if reason:
        payload["reason"] = str(reason)
    return payload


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
        "SCALE_J7_BOOT_RETRIES",
        "SCALE_J7_BOOT_POLL_SECONDS",
        "SCALE_J7_EPISODE_STEPS",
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
            env=build_safe_subprocess_env(),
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
    lock_file: pathlib.Path = DEFAULT_SCALE_LOCK_FILE
    target_url: str = "http://backend"
    frontend_url: str = "http://frontend:8080"
    gateway_url: str = "http://agentcc-gateway:8080"
    collector_url: str = "http://fi-collector:4318"
    collector_admin_url: str = "http://fi-collector:9464"
    daytona_url: str = "http://mock-daytona:8080"
    locust_image: str = "futureagi-scale-locust:e2e-local"
    probe_image: str = "futureagi-scale-probe:e2e-local"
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
    (diag_dir / "reason.txt").write_text(
        f"{redact_diagnostics_text(reason)}\n", encoding="utf-8"
    )

    ps_res = exec_fn([*compose_base, "ps", "-a"], timeout=20.0)
    (diag_dir / "compose-ps.txt").write_text(
        redact_diagnostics_text(
            ps_res.stdout
            + (f"\n--- stderr ---\n{ps_res.stderr}" if ps_res.stderr else "")
        ),
        encoding="utf-8",
    )

    logs_res = exec_fn(
        [*compose_base, "logs", "--no-color", "--tail=200"], timeout=30.0
    )
    (diag_dir / "compose-logs-tail.txt").write_text(
        redact_diagnostics_text(
            logs_res.stdout[-512_000:]
            + (
                f"\n--- stderr ---\n{logs_res.stderr[-64_000:]}"
                if logs_res.stderr
                else ""
            )
        ),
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


_STOP_CHECK_STDERR_RE = re.compile(
    r"scale_locust mandatory stop check failed \([^)]+\):\s*(.+)"
)
_OUTPUT_WRITE_ERR_RE = re.compile(r"scale_locust output write failed \([^)]+\):\s*.+")
_PY_EXCEPTION_LINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception):\s+.+")
_LOCUST_LOG_ERR_RE = re.compile(r"\b(?:ERROR|CRITICAL)/[^\s]+:\s+.+")
_LOCUST_TABLE_NOISE_RE = re.compile(
    r"^(?:"
    r"[-|+=\s]+|"
    r"Type\s+Name\b.*|"
    r"Response time percentiles\b.*|"
    r"(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|Aggregated)\s+.*|"
    r".*\bINFO/locust\.main:\s+Shutting down\b.*"
    r")$"
)


def _extract_output_write_error(redacted_stderr: str) -> str | None:
    for line in reversed(redacted_stderr.splitlines()):
        match = _OUTPUT_WRITE_ERR_RE.search(line)
        if match:
            return match.group(0).strip()
    return None


def _extract_locust_error_summary(redacted_stderr: str) -> str | None:
    lines = [line.strip() for line in redacted_stderr.splitlines() if line.strip()]
    if not lines:
        return None
    write_err = _extract_output_write_error(redacted_stderr)
    if write_err:
        return write_err
    for line in reversed(lines):
        if _PY_EXCEPTION_LINE_RE.match(line):
            return line
    for line in reversed(lines):
        if _LOCUST_LOG_ERR_RE.search(line):
            return line
    for line in reversed(lines):
        if not _LOCUST_TABLE_NOISE_RE.match(line):
            return line
    return lines[-1]


def _read_failed_stop_checks(
    handoff_path: pathlib.Path, locust_stderr: str = ""
) -> list[str]:
    checks: list[str] = []
    if handoff_path.is_file():
        try:
            data = json.loads(handoff_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        raw = data.get("failed_stop_checks") if isinstance(data, Mapping) else None
        if isinstance(raw, list):
            checks.extend(str(item).strip() for item in raw if str(item).strip())
    if not checks and locust_stderr:
        for match in _STOP_CHECK_STDERR_RE.finditer(locust_stderr):
            for part in match.group(1).split(","):
                cleaned = part.strip()
                if cleaned:
                    checks.append(cleaned)
    return list(dict.fromkeys(checks))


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
        self._in_teardown = False
        self._lock_fd: int | None = None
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

    def _acquire_exclusive_lock(self) -> None:
        lock_path = self.config.lock_file
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise RunnerRefusedError(
                f"another scale run already holds lock {lock_path}"
            ) from exc
        self._lock_fd = fd

    def _release_exclusive_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    def _check_local_docker_context(self) -> None:
        res = self.exec_fn(
            [
                "docker",
                "context",
                "inspect",
                "--format",
                "{{.Endpoints.docker.Host}}",
            ],
            timeout=15.0,
        )
        if res.returncode != 0:
            raise RunnerRefusedError(
                f"could not inspect active Docker context: {redact_diagnostics_text(res.stderr.strip())}"
            )
        endpoint = res.stdout.strip()
        if endpoint and not endpoint.startswith("unix://"):
            raise RunnerRefusedError(
                f"refusing non-local Docker context endpoint {endpoint!r}; scale stack must run on a local daemon"
            )

    def _check_existing_project_containers(self) -> None:
        res = self.exec_fn(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={self.compose_project}",
                "-q",
            ],
            timeout=15.0,
        )
        if res.returncode != 0:
            raise RunnerRefusedError(
                f"could not check existing containers for {self.compose_project}: {res.stderr.strip()}"
            )
        existing = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        if existing:
            raise RunnerRefusedError(
                f"refusing scale run: compose project {self.compose_project!r} already has {len(existing)} container(s)"
            )

    def _capture_image_ids(self) -> dict[str, str]:
        images: dict[str, str] = {}
        ps_res = self.exec_fn(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={self.compose_project}",
                "-q",
            ],
            timeout=15.0,
        )
        if ps_res.returncode == 0 and ps_res.stdout.strip():
            ids = [line.strip() for line in ps_res.stdout.splitlines() if line.strip()]
            insp = self.exec_fn(
                [
                    "docker",
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "com.docker.compose.service"}}={{.Image}}',
                    "--",
                    *ids,
                ],
                timeout=15.0,
            )
            if insp.returncode == 0:
                for line in insp.stdout.splitlines():
                    if "=" in line:
                        svc, img_id = line.split("=", 1)
                        svc = svc.strip()
                        img_id = img_id.strip()
                        if svc and img_id:
                            images[svc] = img_id
        for role, ref in (
            ("locust", self.config.locust_image),
            ("probe", self.config.probe_image),
        ):
            img_res = self.exec_fn(
                ["docker", "image", "inspect", "--format", "{{.Id}}", ref],
                timeout=15.0,
            )
            if img_res.returncode == 0 and img_res.stdout.strip():
                images[role] = img_res.stdout.strip().splitlines()[0].strip()
        return images

    def _validate_preconditions(self) -> PhaseSchedule:
        if self.config.journey not in JOURNEYS:
            raise RunnerRefusedError(f"unknown journey: {self.config.journey!r}")
        if os.environ.get("DOCKER_HOST", "").strip():
            raise RunnerRefusedError(
                "refusing scale run while DOCKER_HOST is set in the environment"
            )
        if os.environ.get("DOCKER_CONTEXT", "").strip():
            raise RunnerRefusedError(
                "refusing scale run while DOCKER_CONTEXT is set in the environment"
            )
        self.compose_base = build_compose_base_argv(
            repo_root=self.config.repo_root,
            compose_project=self.compose_project,
            env_file=self.config.env_file,
        )
        if self.config.out_dir.exists():
            if not self.config.out_dir.is_dir():
                raise RunnerRefusedError(
                    f"--out path exists and is not a directory: {self.config.out_dir}"
                )
            if any(self.config.out_dir.iterdir()):
                raise RunnerRefusedError(
                    f"refusing non-empty --out directory: {self.config.out_dir}"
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
        try:
            return PhaseSchedule.from_env(self.config.journey)
        except ValueError as exc:
            raise RunnerRefusedError(f"invalid phase schedule: {exc}") from exc

    def _install_signal_handlers(self) -> dict[int, Any]:
        previous: dict[int, Any] = {}
        if not self.install_signals:
            return previous

        def _handle(signum: int, _frame: Any) -> None:
            if self._in_teardown:
                self.preempted.set()
                return
            if self.preempted.is_set():
                return
            self.preempted.set()
            raise PreemptedError(f"interrupted by signal {signum}")

        handled_signals: list[int] = [signal.SIGTERM, signal.SIGINT]
        if hasattr(signal, "SIGHUP"):
            handled_signals.append(signal.SIGHUP)
        for sig in handled_signals:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle)
        return previous

    def _restore_signal_handlers(self, previous: Mapping[int, Any]) -> None:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    def _write_interrupted_run(
        self, schedule: PhaseSchedule, images: Mapping[str, str] | None = None
    ) -> None:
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
                images=images,
            ),
        )

    def _teardown_stack(self) -> bool:
        self._last_teardown_error = ""
        for name in (
            self.locust_container,
            self.probe_container,
            self.preflight_container,
        ):
            self.exec_fn(["docker", "rm", "-f", name], timeout=15.0)
        down_res = self.exec_fn(
            [*self.compose_base, "down", "-v", "--remove-orphans"],
            timeout=COMPOSE_DOWN_TIMEOUT_SECONDS,
        )
        if down_res.returncode != 0:
            combined = "\n".join(
                part.strip()
                for part in (down_res.stdout, down_res.stderr)
                if part and part.strip()
            )
            redacted = redact_diagnostics_text(combined)
            summary = (
                f"docker compose down failed (rc={down_res.returncode}): "
                f"{redacted.splitlines()[-1][:300]}"
                if redacted
                else f"docker compose down failed (rc={down_res.returncode}); stack may still be running"
            )
            self._last_teardown_error = summary
            print(f"scale_runner error: {summary}", file=sys.stderr)
            if self.config.out_dir.is_dir():
                try:
                    diag_dir = self.config.out_dir / "diagnostics"
                    diag_dir.mkdir(parents=True, exist_ok=True)
                    detail = f"{summary}\n"
                    if redacted:
                        detail += f"\n{redacted[-64_000:].rstrip()}\n"
                    (diag_dir / "teardown-error.txt").write_text(
                        detail, encoding="utf-8"
                    )
                except OSError as exc:
                    print(
                        f"scale_runner warning: failed to write teardown-error.txt: {exc}",
                        file=sys.stderr,
                    )
            return False
        return True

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
                    "-e",
                    "GPG_KEY=",
                    "-e",
                    "PYTHON_GET_PIP_URL=",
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
            schedule = self._validate_preconditions()
            self._acquire_exclusive_lock()
        except RunnerRefusedError as exc:
            self._release_exclusive_lock()
            print(f"scale_runner refused: {exc}", file=sys.stderr)
            return EXIT_RUNNER_ERROR

        out_dir = self.config.out_dir
        work_tmp: tempfile.TemporaryDirectory[str] | None = None
        prev_signals: dict[int, Any] = {}
        stack_started = False
        sampler: Any = None
        hold_timer_stop = threading.Event()
        hold_end_timer: threading.Timer | None = None
        probe_thread: threading.Thread | None = None
        exit_code = EXIT_OK
        diag_reason: str | None = None
        captured_images: dict[str, str] = {}
        pending_completed_run: dict[str, Any] | None = None
        intentional_failures = 0
        teardown_ok = True
        out_dir_created = False
        self._last_teardown_error = ""

        class _RunFailed(Exception):
            def __init__(self, code: int, reason: str) -> None:
                super().__init__(reason)
                self.code = code
                self.reason = reason

        try:
            self._check_local_docker_context()
            self._check_existing_project_containers()
            out_dir.mkdir(parents=True, exist_ok=True)
            out_dir_created = True
            work_tmp = tempfile.TemporaryDirectory(prefix="scale-runner-")
            work_root = pathlib.Path(work_tmp.name)
            os.chmod(work_root, 0o700)
            is_root = hasattr(os, "getuid") and os.getuid() == 0
            probe_needs_root_bridge = is_root and not self.config.skip_probes
            work_dir = work_root / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(work_dir, 0o755 if probe_needs_root_bridge else 0o700)
            tokens_file = _write_ephemeral_tokens_file(work_root)
            self.compose_base = build_compose_base_argv(
                repo_root=self.config.repo_root,
                compose_project=self.compose_project,
                env_file=self.config.env_file,
                tokens_file=tokens_file,
            )
            probe_out_dir = out_dir
            if probe_needs_root_bridge:
                probe_out_dir = work_root / "probe-out"
                probe_out_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(probe_out_dir, 0o1777)

            prev_signals = self._install_signal_handlers()
            self._check_preempted()
            stack_started = True
            up_res = self.exec_fn(
                [
                    *self.compose_base,
                    "up",
                    "-d",
                    "--wait",
                    "--wait-timeout",
                    str(COMPOSE_UP_WAIT_TIMEOUT_SECONDS),
                ],
                cwd=self.config.repo_root,
                timeout=COMPOSE_UP_TIMEOUT_SECONDS,
            )
            if up_res.returncode != 0:
                combined_up = "\n".join(
                    part.strip()
                    for part in (up_res.stdout, up_res.stderr)
                    if part and part.strip()
                )
                redacted_up = redact_diagnostics_text(combined_up)
                if redacted_up:
                    diag_dir = out_dir / "diagnostics"
                    diag_dir.mkdir(parents=True, exist_ok=True)
                    (diag_dir / "compose-up-error.txt").write_text(
                        redacted_up[-64_000:].rstrip() + "\n", encoding="utf-8"
                    )
                    last_line = [
                        ln.strip() for ln in redacted_up.splitlines() if ln.strip()
                    ][-1]
                    diag_reason = (
                        f"docker compose up failed (rc={up_res.returncode}): "
                        f"{last_line[:300]}"
                    )
                else:
                    diag_reason = f"docker compose up failed (rc={up_res.returncode})"
                print(f"scale_runner: {diag_reason}", file=sys.stderr)
                raise _RunFailed(EXIT_RUNNER_ERROR, diag_reason)

            captured_images = self._capture_image_ids()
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
                if schedule.hold_seconds > 0:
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
                if locust_res.returncode != 0 and not self.config.skip_probes:
                    self.exec_fn(
                        ["docker", "rm", "-f", self.probe_container], timeout=15.0
                    )
                probe_thread.join(timeout=60.0)
                if probe_thread.is_alive():
                    if not self.config.skip_probes:
                        self.exec_fn(
                            ["docker", "rm", "-f", self.probe_container], timeout=15.0
                        )
                    probe_errors.append(
                        "probe container exceeded post-locust join timeout and was removed"
                    )
                    probe_thread.join(timeout=15.0)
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
                    redact_diagnostics_text("\n".join(probe_errors)) + "\n",
                    encoding="utf-8",
                )

            intentional_failures = _read_intentional_failures(
                work_dir / "load-handoff.json"
            )

            if locust_res.returncode != 0:
                failed_checks = _read_failed_stop_checks(
                    work_dir / "load-handoff.json", locust_res.stderr
                )
                if locust_res.stderr.strip():
                    diag_dir = out_dir / "diagnostics"
                    diag_dir.mkdir(parents=True, exist_ok=True)
                    (diag_dir / "locust-stderr.txt").write_text(
                        redact_diagnostics_text(locust_res.stderr[-64_000:]).rstrip()
                        + "\n",
                        encoding="utf-8",
                    )
                if sampler is not None:
                    active_s, sampler = sampler, None
                    try:
                        try:
                            partial_resources = active_s.stop(require_reads=False)
                        except TypeError:
                            partial_resources = active_s.stop()
                        if partial_resources.get("containers"):
                            _write_json_atomic(
                                out_dir / "resources.json", partial_resources
                            )
                    except PreemptedError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        print(
                            f"scale_runner warning: failed to save partial resources: {exc}",
                            file=sys.stderr,
                        )
                redacted_stderr = redact_diagnostics_text(locust_res.stderr)
                write_err = _extract_output_write_error(redacted_stderr)
                if failed_checks and write_err:
                    diag_reason = redact_diagnostics_text(
                        f"locust exited {locust_res.returncode} "
                        f"(failed stop checks: {', '.join(failed_checks)}; {write_err})"
                    )
                elif failed_checks:
                    diag_reason = redact_diagnostics_text(
                        f"locust exited {locust_res.returncode} "
                        f"(failed stop checks: {', '.join(failed_checks)})"
                    )
                else:
                    summary = _extract_locust_error_summary(redacted_stderr)
                    if summary:
                        diag_reason = (
                            f"locust exited {locust_res.returncode}: {summary}"
                        )
                    else:
                        diag_reason = f"locust exited {locust_res.returncode}"
                print(f"scale_runner: {diag_reason}", file=sys.stderr)
                raise _RunFailed(EXIT_RUNNER_ERROR, diag_reason)

            if not (out_dir / "load.json").is_file():
                diag_reason = "locust exited 0 without writing load.json"
                print(f"scale_runner: {diag_reason}", file=sys.stderr)
                raise _RunFailed(EXIT_RUNNER_ERROR, diag_reason)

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

            active_s, sampler = sampler, None
            try:
                try:
                    resources_payload = active_s.stop(
                        require_reads=(drain_res.returncode == 0)
                    )
                except TypeError:
                    resources_payload = active_s.stop()
            except ResourceCoverageError as exc:
                if exc.resources.get("containers"):
                    try:
                        _write_json_atomic(out_dir / "resources.json", exc.resources)
                    except OSError as save_exc:
                        print(
                            f"scale_runner warning: failed to save partial resources: {save_exc}",
                            file=sys.stderr,
                        )
                diag_reason = str(exc)
                print(f"scale_runner error: {diag_reason}", file=sys.stderr)
                raise _RunFailed(EXIT_RUNNER_ERROR, diag_reason) from exc
            if drain_res.returncode == EXIT_DRAIN_ERROR:
                if resources_payload.get("containers"):
                    _write_json_atomic(out_dir / "resources.json", resources_payload)
                diag_reason = f"drain adapter exited 5: {drain_res.stderr.strip()}"
                print(
                    drain_res.stderr.strip() or "drain adapter failed", file=sys.stderr
                )
                raise _RunFailed(EXIT_DRAIN_ERROR, diag_reason)
            if drain_res.returncode != 0:
                if resources_payload.get("containers"):
                    _write_json_atomic(out_dir / "resources.json", resources_payload)
                diag_reason = f"drain exited {drain_res.returncode}"
                print(drain_res.stderr.strip() or diag_reason, file=sys.stderr)
                raise _RunFailed(EXIT_RUNNER_ERROR, diag_reason)
            if not resources_payload.get("containers"):
                raise RunnerRefusedError(
                    "resource sampler captured zero containers; refusing unmeasured run"
                )
            _write_json_atomic(out_dir / "resources.json", resources_payload)

            needs_diag, drain_diag_reason = _needs_diagnostics_from_drain(
                drain_out_path
            )
            if needs_diag:
                diag_reason = drain_diag_reason

            pending_completed_run = build_run_json(
                journey=self.config.journey,
                run_id=self.run_id,
                head=self.config.head,
                implementation=self.config.implementation,
                version=self.config.version or self.config.head,
                outcome="completed",
                exit_code=EXIT_OK,
                intentional_failures=intentional_failures,
                phases=schedule.phases_metadata(),
                images=captured_images,
            )
            exit_code = EXIT_OK
        except PreemptedError:
            self._write_interrupted_run(schedule, images=captured_images)
            exit_code = EXIT_INTERRUPTED
        except _RunFailed as exc:
            diag_reason = exc.reason
            exit_code = exc.code
        except RunnerRefusedError as exc:
            diag_reason = str(exc)
            print(f"scale_runner refused: {exc}", file=sys.stderr)
            exit_code = EXIT_RUNNER_ERROR
        except Exception as exc:  # noqa: BLE001
            diag_reason = f"unhandled error: {type(exc).__name__}: {exc}"
            print(f"scale_runner error: {diag_reason}", file=sys.stderr)
            exit_code = EXIT_RUNNER_ERROR
        finally:
            self._in_teardown = True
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
                teardown_ok = self._teardown_stack()
            if probe_thread is not None:
                probe_thread.join(timeout=5.0)
            if work_tmp is not None:
                work_tmp.cleanup()
            self._release_exclusive_lock()
            if prev_signals:
                self._restore_signal_handlers(prev_signals)
            self._in_teardown = False
        if not teardown_ok:
            td_note = (
                self._last_teardown_error
                or "docker compose down failed; stack may still be running"
            )
            if exit_code == EXIT_OK:
                exit_code = EXIT_RUNNER_ERROR
                diag_reason = f"teardown failed: {td_note}"
            elif diag_reason:
                diag_reason = f"{diag_reason}; teardown failed: {td_note}"
            else:
                diag_reason = f"teardown failed: {td_note}"
        if pending_completed_run is not None and exit_code == EXIT_OK:
            _write_json_atomic(out_dir / "run.json", pending_completed_run)
        elif out_dir_created and exit_code not in (EXIT_OK, EXIT_INTERRUPTED):
            try:
                _write_json_atomic(
                    out_dir / "run.json",
                    build_run_json(
                        journey=self.config.journey,
                        run_id=self.run_id,
                        head=self.config.head,
                        implementation=self.config.implementation,
                        version=self.config.version or self.config.head,
                        outcome="failed",
                        exit_code=exit_code,
                        intentional_failures=intentional_failures,
                        phases=schedule.phases_metadata(),
                        images=captured_images,
                        reason=_sanitize_run_reason(
                            diag_reason or f"scale runner exited {exit_code}"
                        ),
                    ),
                )
            except OSError as exc:
                print(
                    f"scale_runner warning: failed to write failed run.json: {exc}",
                    file=sys.stderr,
                )
        return exit_code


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
    ap.add_argument(
        "--lock-file",
        default=str(DEFAULT_SCALE_LOCK_FILE),
    )
    ap.add_argument("--target-url", default="http://backend")
    ap.add_argument("--frontend-url", default="http://frontend:8080")
    ap.add_argument("--gateway-url", default="http://agentcc-gateway:8080")
    ap.add_argument("--collector-url", default="http://fi-collector:4318")
    ap.add_argument("--collector-admin-url", default="http://fi-collector:9464")
    ap.add_argument("--daytona-url", default="http://mock-daytona:8080")
    ap.add_argument("--locust-image", default="futureagi-scale-locust:e2e-local")
    ap.add_argument("--probe-image", default="futureagi-scale-probe:e2e-local")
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
        lock_file=pathlib.Path(args.lock_file).expanduser(),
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
