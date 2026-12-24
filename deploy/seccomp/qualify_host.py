#!/usr/bin/env python3
"""Host qualification runner for the hardened code-executor container.

Verifies profile checksums, AppArmor enforcement, Docker container confinement,
Python and JavaScript sandbox evaluations, read-only process limits, denial
probes, userns-remap clean refusal, and per-phase AppArmor audit log counts,
emitting a secret-free JSON report.

Standard library only so the script runs cleanly under ``python3 -I`` on any
target host without installing dependencies.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "code-executor-host-qualification/v1"
APPARMOR_PROFILE_NAME = "fa-code-executor"
SECCOMP_PROFILE_NAME = "fa-code-executor.json"
DEFAULT_API_URL = "http://127.0.0.1:8060"
DEFAULT_CONTAINER = "code-executor"
DEFAULT_TIMEOUT_SECONDS = 30
REVISION_LABEL = "org.opencontainers.image.revision"

_SHA256_LINE_RE = re.compile(r"^([0-9a-f]{64}) [ *](.+)$")
_APPARMOR_DENIED_RE = re.compile(r'apparmor="DENIED"')
_APPARMOR_PROFILE_RE = re.compile(r'profile="([^"]+)"')
_APPARMOR_OPERATION_RE = re.compile(r'operation="([^"]+)"')

# Expected AppArmor kernel denials during the negative denial-probe phase.
# Includes ptrace on killed runs (nsjail reads /proc/<pid>/syscall after killing
# a timed-out or signalled child) plus mount/capability/socket denials triggered
# directly by the denial probes.
EXPECTED_PROBE_DENIAL_OPERATIONS: frozenset[str] = frozenset(
    {
        "ptrace",
        "mount",
        "capable",
        "create",
        "signal",
    }
)

PYTHON_EVAL_CODE = (
    "import os, socket\n"
    "def evaluate(**kwargs):\n"
    "    return {\n"
    "        'sum': 6 * 7,\n"
    "        'host': socket.gethostname(),\n"
    "        'proc_self': os.path.exists('/proc/self'),\n"
    "    }\n"
)

JAVASCRIPT_EVAL_CODE = (
    "function evaluate() {\n"
    "  return {sum: 6 * 7, pid: process.pid, cwd: process.cwd()};\n"
    "}\n"
)

PROCESS_LIMIT_PROBE_CODE = (
    "import resource\n"
    "def evaluate(**kwargs):\n"
    "    soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)\n"
    "    pids_max = None\n"
    "    for path in ('/sys/fs/cgroup/pids.max', '/sys/fs/cgroup/pids/pids.max'):\n"
    "        try:\n"
    "            with open(path, 'r', encoding='utf-8') as handle:\n"
    "                pids_max = handle.read().strip()\n"
    "            break\n"
    "        except OSError:\n"
    "            pass\n"
    "    return {\n"
    "        'rlimit_nproc_soft': soft,\n"
    "        'rlimit_nproc_hard': hard,\n"
    "        'pids_max': pids_max,\n"
    "    }\n"
)

DENIAL_PROBES: Mapping[str, str] = {
    "mount": (
        "import ctypes, errno\n"
        "def evaluate(**kwargs):\n"
        "    libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
        "    rc = libc.mount(b'none', b'/tmp', b'tmpfs', 0, None)\n"
        "    err = ctypes.get_errno()\n"
        "    return {'denied': rc != 0, 'rc': rc, 'errno': err, 'name': errno.errorcode.get(err, '')}\n"
    ),
    "ptrace": (
        "import ctypes, errno\n"
        "def evaluate(**kwargs):\n"
        "    libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
        "    rc = libc.ptrace(0, 1, 0, 0)\n"
        "    err = ctypes.get_errno()\n"
        "    return {'denied': rc != 0, 'rc': rc, 'errno': err, 'name': errno.errorcode.get(err, '')}\n"
    ),
    "raw_socket": (
        "import errno, socket\n"
        "def evaluate(**kwargs):\n"
        "    try:\n"
        "        sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)\n"
        "        sock.close()\n"
        "        return {'denied': False}\n"
        "    except OSError as exc:\n"
        "        return {'denied': True, 'errno': exc.errno, 'name': errno.errorcode.get(exc.errno or 0, '')}\n"
    ),
    "blocked_egress": (
        "import errno, socket\n"
        "def evaluate(**kwargs):\n"
        "    targets = [('169.254.169.254', 80), ('127.0.0.1', 8060)]\n"
        "    results = []\n"
        "    for host, port in targets:\n"
        "        try:\n"
        "            with socket.create_connection((host, port), timeout=2):\n"
        "                results.append({'target': f'{host}:{port}', 'denied': False})\n"
        "        except OSError as exc:\n"
        "            results.append({'target': f'{host}:{port}', 'denied': True, 'errno': exc.errno, 'name': errno.errorcode.get(exc.errno or 0, '')})\n"
        "    return {'denied': all(item['denied'] for item in results), 'targets': results}\n"
    ),
}

SANDBOX_HOST_REFUSAL_MARKERS = (
    "nsjail could not",
    "launching child process failed",
    "userns",
)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class QualificationConfig:
    repo_root: Path
    container: str = DEFAULT_CONTAINER
    api_url: str = DEFAULT_API_URL
    token: str = ""
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    expected_digest: str = ""
    expected_revision: str = ""
    apparmor_enabled_path: Path = Path("/sys/module/apparmor/parameters/enabled")
    apparmor_profiles_path: Path = Path("/sys/kernel/security/apparmor/profiles")
    apparmor_policy_dir: Path = Path("/sys/kernel/security/apparmor/policy/profiles")


CommandRunner = Callable[[Sequence[str]], CommandResult]
ExecuteCaller = Callable[[str, str, int], dict[str, Any]]
AuditLogReader = Callable[[], Sequence[str] | None]


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _sanitize_value(value: Any, secret: str) -> Any:
    if not secret:
        return value
    if isinstance(value, str):
        return _redact_secret(value, secret)
    if isinstance(value, list):
        return [_sanitize_value(item, secret) for item in value]
    if isinstance(value, dict):
        return {
            _redact_secret(str(k), secret): _sanitize_value(v, secret)
            for k, v in value.items()
        }
    return value


def _decode_subprocess_output(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw


def default_command_runner(argv: Sequence[str]) -> CommandResult:
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)
    except OSError as exc:
        return CommandResult(127, "", str(exc))
    except subprocess.TimeoutExpired as exc:
        stdout = _decode_subprocess_output(exc.stdout)
        stderr = _decode_subprocess_output(exc.stderr) or "command timed out"
        return CommandResult(124, stdout, stderr)


def default_audit_log_reader(
    runner: CommandRunner = default_command_runner,
) -> list[str] | None:
    """Read kernel audit lines from dmesg or journalctl, returning None if unreadable."""
    for cmd in (("dmesg",), ("journalctl", "-k", "--no-pager", "-n", "2000")):
        res = runner(cmd)
        if res.returncode == 0:
            return res.stdout.splitlines()
    return None


def make_http_executor(api_url: str, token: str) -> ExecuteCaller:
    base = api_url.rstrip("/")

    def _call(language: str, code: str, timeout: int) -> dict[str, Any]:
        payload = json.dumps(
            {"code": code, "language": language, "timeout": timeout}
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            f"{base}/execute",
            data=payload,
            method="POST",
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=max(timeout + 15, 30)) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                return (
                    parsed
                    if isinstance(parsed, dict)
                    else {"status": "error", "data": raw}
                )
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    parsed.setdefault("http_status", exc.code)
                    return parsed
            except ValueError:
                pass
            return {
                "status": "error",
                "http_status": exc.code,
                "data": _redact_secret(body or f"HTTP {exc.code}", token),
            }
        except (OSError, ValueError) as exc:
            return {
                "status": "error",
                "transport_error": True,
                "data": _redact_secret(f"{type(exc).__name__}: {exc}", token),
            }

    return _call


def verify_profile_checksums(repo_root: Path) -> dict[str, Any]:
    """Verify seccomp and AppArmor SHA256SUMS files and Helm seccomp parity."""
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    sum_dirs = (
        ("seccomp", repo_root / "deploy" / "seccomp"),
        ("apparmor", repo_root / "deploy" / "apparmor"),
    )
    for group, directory in sum_dirs:
        sums_path = directory / "SHA256SUMS"
        if not sums_path.is_file():
            errors.append(f"missing {sums_path.relative_to(repo_root)}")
            continue
        entries = [
            line
            for line in sums_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if not entries:
            errors.append(f"empty {sums_path.relative_to(repo_root)}")
            continue
        for line in entries:
            match = _SHA256_LINE_RE.fullmatch(line)
            if match is None:
                errors.append(
                    f"malformed checksum line in {sums_path.relative_to(repo_root)}"
                )
                continue
            expected_sha, filename = match.group(1), match.group(2)
            target = directory / filename
            if not target.is_file():
                errors.append(f"missing profile file {group}/{filename}")
                checks.append(
                    {"group": group, "file": filename, "ok": False, "reason": "missing"}
                )
                continue
            actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            ok = actual_sha == expected_sha
            if not ok:
                errors.append(f"checksum mismatch for {group}/{filename}")
            checks.append(
                {
                    "group": group,
                    "file": filename,
                    "expected": expected_sha,
                    "actual": actual_sha,
                    "ok": ok,
                }
            )

    seccomp_file = repo_root / "deploy" / "seccomp" / SECCOMP_PROFILE_NAME
    helm_seccomp = (
        repo_root
        / "deploy"
        / "helm"
        / "futureagi"
        / "files"
        / "seccomp"
        / SECCOMP_PROFILE_NAME
    )
    if seccomp_file.is_file() and helm_seccomp.is_file():
        helm_match = seccomp_file.read_bytes() == helm_seccomp.read_bytes()
        checks.append(
            {
                "group": "helm-seccomp-parity",
                "file": SECCOMP_PROFILE_NAME,
                "ok": helm_match,
            }
        )
        if not helm_match:
            errors.append(
                "helm seccomp copy differs from deploy/seccomp/fa-code-executor.json"
            )
    else:
        errors.append("missing seccomp profile or helm seccomp copy")

    return {
        "status": "pass" if not errors and checks else "fail",
        "checked": len(checks),
        "errors": errors,
        "files": checks,
    }


def check_userns_remap(runner: CommandRunner) -> dict[str, Any]:
    """Inspect Docker daemon info for userns-remap."""
    res = runner(["docker", "info", "--format", "{{json .}}"])
    if res.returncode != 0:
        return {
            "status": "fail",
            "userns_remap": False,
            "error": (res.stderr or res.stdout).strip()[:400],
        }
    try:
        info = json.loads(res.stdout)
    except ValueError as exc:
        return {
            "status": "fail",
            "userns_remap": False,
            "error": f"invalid docker info JSON: {exc}",
        }

    sec_opts = info.get("SecurityOptions") or []
    remap = any(
        "name=userns" in str(opt).lower() or str(opt).strip().lower() == "userns"
        for opt in sec_opts
    )
    return {
        "status": "pass",
        "userns_remap": remap,
        "security_options": [str(opt) for opt in sec_opts],
        "server_version": str(info.get("ServerVersion") or ""),
    }


def check_apparmor_host(config: QualificationConfig) -> dict[str, Any]:
    """Confirm fa-code-executor is loaded in enforce mode on AppArmor hosts."""
    try:
        enabled_raw = config.apparmor_enabled_path.read_text(encoding="utf-8").strip()
    except OSError:
        return {
            "status": "skipped",
            "enabled": False,
            "reason": "apparmor_not_enabled",
        }

    if enabled_raw.upper() != "Y":
        return {
            "status": "skipped",
            "enabled": False,
            "reason": f"apparmor_disabled:{enabled_raw}",
        }

    mode = _read_loaded_apparmor_mode(
        config.apparmor_profiles_path,
        config.apparmor_policy_dir,
        APPARMOR_PROFILE_NAME,
    )
    if mode is None:
        return {
            "status": "fail",
            "enabled": True,
            "profile": APPARMOR_PROFILE_NAME,
            "mode": None,
            "error": f"AppArmor profile {APPARMOR_PROFILE_NAME} is not loaded",
        }
    if mode != "enforce":
        return {
            "status": "fail",
            "enabled": True,
            "profile": APPARMOR_PROFILE_NAME,
            "mode": mode,
            "error": f"AppArmor profile {APPARMOR_PROFILE_NAME} is loaded in {mode!r} mode, expected 'enforce'",
        }
    return {
        "status": "pass",
        "enabled": True,
        "profile": APPARMOR_PROFILE_NAME,
        "mode": mode,
    }


def _read_loaded_apparmor_mode(
    profiles_path: Path,
    policy_dir: Path,
    profile_name: str,
) -> str | None:
    try:
        text = profiles_path.read_text(encoding="utf-8")
        pattern = re.compile(rf"^{re.escape(profile_name)}\s+\(([^)]+)\)\s*$")
        for line in text.splitlines():
            match = pattern.match(line.strip())
            if match:
                return match.group(1).strip()
    except OSError:
        pass

    try:
        for entry in policy_dir.iterdir():
            name_file = entry / "name"
            if (
                name_file.is_file()
                and name_file.read_text(encoding="utf-8").strip() == profile_name
            ):
                mode_file = entry / "mode"
                if mode_file.is_file():
                    return mode_file.read_text(encoding="utf-8").strip()
                return "enforce"
    except OSError:
        pass

    return None


def _is_non_root_user(user_spec: str) -> bool:
    spec = user_spec.strip()
    if not spec:
        return False
    uid_part = spec.split(":", 1)[0].strip().lower()
    return uid_part not in {"", "0", "root"}


def _normalize_cap(cap: str) -> str:
    upper = cap.strip().upper()
    return upper[4:] if upper.startswith("CAP_") else upper


def inspect_container_confinement(
    config: QualificationConfig,
    runner: CommandRunner,
    *,
    apparmor_enabled: bool,
) -> dict[str, Any]:
    """Assert Docker confinement properties from ``docker inspect``."""
    res = runner(["docker", "inspect", config.container])
    if res.returncode != 0:
        return {
            "status": "fail",
            "error": (res.stderr or res.stdout).strip()[:400],
        }
    try:
        parsed = json.loads(res.stdout)
    except ValueError as exc:
        return {"status": "fail", "error": f"invalid docker inspect JSON: {exc}"}

    obj = parsed[0] if isinstance(parsed, list) and parsed else parsed
    if not isinstance(obj, dict):
        return {"status": "fail", "error": "docker inspect returned empty object"}

    host_cfg = obj.get("HostConfig") or {}
    cfg = obj.get("Config") or {}
    labels = cfg.get("Labels") or {}

    failures: list[str] = []

    privileged = host_cfg.get("Privileged")
    if privileged is not False:
        failures.append(f"Privileged must be false (got {privileged!r})")

    cap_drop = [_normalize_cap(c) for c in (host_cfg.get("CapDrop") or [])]
    if "ALL" not in cap_drop:
        failures.append(f"CapDrop must include ALL (got {host_cfg.get('CapDrop')!r})")

    cap_add = [_normalize_cap(c) for c in (host_cfg.get("CapAdd") or [])]
    extra_caps = [c for c in cap_add if c != "NET_ADMIN"]
    if extra_caps:
        failures.append(f"CapAdd allows only NET_ADMIN (unexpected: {extra_caps})")

    readonly_rootfs = host_cfg.get("ReadonlyRootfs")
    if readonly_rootfs is not True:
        failures.append(f"ReadonlyRootfs must be true (got {readonly_rootfs!r})")

    user_spec = str(cfg.get("User") or "")
    if not _is_non_root_user(user_spec):
        failures.append(f"User must be non-root (got {user_spec!r})")

    security_opts = [str(opt) for opt in (host_cfg.get("SecurityOpt") or [])]
    seccomp_opt = ""
    apparmor_opt = ""
    for opt in security_opts:
        parts = re.split(r"[:=]", opt, maxsplit=1)
        if len(parts) != 2:
            continue
        key_l = parts[0].strip().lower()
        val_s = parts[1].strip()
        if key_l == "seccomp":
            seccomp_opt = val_s
        elif key_l == "apparmor":
            apparmor_opt = val_s

    disallowed_seccomp = {"", "unconfined", "default", "builtin"}
    if seccomp_opt.lower() in disallowed_seccomp:
        failures.append(
            "named seccomp profile required (seccomp must not be empty, unconfined, default, or builtin)"
        )

    effective_apparmor = str(obj.get("AppArmorProfile") or apparmor_opt or "")
    if apparmor_enabled:
        if effective_apparmor != APPARMOR_PROFILE_NAME:
            failures.append(
                f"AppArmorProfile must be {APPARMOR_PROFILE_NAME!r} (got {effective_apparmor!r})"
            )
    elif apparmor_opt.lower() == "unconfined":
        failures.append("apparmor security_opt must not be unconfined")

    repo_digests: list[str] = []
    image_id = str(obj.get("Image") or "")
    if image_id:
        img_res = runner(["docker", "image", "inspect", image_id])
        if img_res.returncode == 0:
            try:
                img_parsed = json.loads(img_res.stdout)
                img_obj = (
                    img_parsed[0]
                    if isinstance(img_parsed, list) and img_parsed
                    else img_parsed
                )
                if isinstance(img_obj, dict):
                    repo_digests = [str(d) for d in (img_obj.get("RepoDigests") or [])]
            except ValueError:
                pass

    if config.expected_digest:
        want_suffix = f"@{config.expected_digest}"
        if not any(d.endswith(want_suffix) for d in repo_digests):
            failures.append(
                f"image RepoDigests do not contain expected digest {config.expected_digest}"
            )

    actual_revision = str(labels.get(REVISION_LABEL) or "")
    if config.expected_revision and actual_revision != config.expected_revision:
        failures.append(
            f"{REVISION_LABEL} mismatch: expected {config.expected_revision}, got {actual_revision!r}"
        )

    return {
        "status": "pass" if not failures else "fail",
        "privileged": privileged,
        "cap_drop": cap_drop,
        "cap_add": cap_add,
        "readonly_rootfs": readonly_rootfs,
        "user": user_spec,
        "seccomp_configured": seccomp_opt.lower() not in disallowed_seccomp,
        "apparmor_profile": effective_apparmor,
        "image_revision": actual_revision or None,
        "repo_digests": repo_digests,
        "failures": failures,
    }


def _classify_apparmor_denials(
    before_lines: Sequence[str],
    after_lines: Sequence[str],
    *,
    profile_name: str = APPARMOR_PROFILE_NAME,
    expected_operations: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Count new apparmor=\"DENIED\" lines for ``profile_name`` between two log snapshots."""
    start = 0
    if before_lines and len(after_lines) >= len(before_lines):
        if list(after_lines[: len(before_lines)]) == list(before_lines):
            start = len(before_lines)
        else:
            # Ring buffer scrolled: advance past the last line seen in before_lines.
            last_before = before_lines[-1]
            for idx in range(len(after_lines) - 1, -1, -1):
                if after_lines[idx] == last_before:
                    start = idx + 1
                    break
    delta = after_lines[start:]

    expected: list[dict[str, str]] = []
    unexpected: list[dict[str, str]] = []
    for line in delta:
        if not _APPARMOR_DENIED_RE.search(line):
            continue
        prof_match = _APPARMOR_PROFILE_RE.search(line)
        if prof_match is None or prof_match.group(1) != profile_name:
            continue
        op_match = _APPARMOR_OPERATION_RE.search(line)
        op = op_match.group(1) if op_match else "unknown"
        entry = {"operation": op, "line": line[:400]}
        if op in expected_operations:
            expected.append(entry)
        else:
            unexpected.append(entry)

    return {
        "total": len(expected) + len(unexpected),
        "expected_count": len(expected),
        "unexpected_count": len(unexpected),
        "expected": expected,
        "unexpected": unexpected,
    }


def run_eval_checks(
    executor: ExecuteCaller,
    timeout_seconds: int,
) -> dict[str, dict[str, Any]]:
    """Run passing Python and JavaScript evaluations inside nsjail."""
    py_resp = executor("python", PYTHON_EVAL_CODE, timeout_seconds)
    py_data = py_resp.get("data") if isinstance(py_resp.get("data"), dict) else {}
    py_ok = (
        py_resp.get("status") == "success"
        and py_data.get("sum") == 42
        and py_data.get("host") == "NSJAIL"
        and py_data.get("proc_self") is False
    )

    js_resp = executor("javascript", JAVASCRIPT_EVAL_CODE, timeout_seconds)
    js_data = js_resp.get("data") if isinstance(js_resp.get("data"), dict) else {}
    js_ok = (
        js_resp.get("status") == "success"
        and js_data.get("sum") == 42
        and js_data.get("pid") == 1
        and js_data.get("cwd") == "/tmp"
    )

    return {
        "eval_python": {
            "status": "pass" if py_ok else "fail",
            "response_status": py_resp.get("status"),
            "data": py_data if py_data else py_resp.get("data"),
        },
        "eval_javascript": {
            "status": "pass" if js_ok else "fail",
            "response_status": js_resp.get("status"),
            "data": js_data if js_data else js_resp.get("data"),
        },
    }


def run_process_limit_check(
    executor: ExecuteCaller,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Read-only check of RLIMIT_NPROC and cgroup pids.max inside the jail."""
    resp = executor("python", PROCESS_LIMIT_PROBE_CODE, timeout_seconds)
    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    soft = data.get("rlimit_nproc_soft")
    hard = data.get("rlimit_nproc_hard")
    pids_max = data.get("pids_max")

    bounded = (
        resp.get("status") == "success"
        and isinstance(soft, int)
        and isinstance(hard, int)
        and soft > 0
        and hard > 0
        and soft <= hard
    )
    return {
        "status": "pass" if bounded else "fail",
        "rlimit_nproc_soft": soft,
        "rlimit_nproc_hard": hard,
        "pids_max": pids_max,
        "response_status": resp.get("status"),
    }


_NON_CONFINEMENT_ERROR_MARKERS = (
    "compilation error:",
    "wrapper error:",
    "preparation error:",
    "invalid request:",
    "syntaxerror",
    "urlerror:",
    "connectionrefusederror:",
    "connectionerror:",
    "oserror:",
    "timeouterror:",
    "http ",
)

_CONFINEMENT_KILL_MARKERS = (
    "sigsys",
    "bad system call",
    "operation not permitted",
    "permission denied",
    "eperm",
    "eacces",
    "seccomp",
    "apparmor",
    "killed",
    "signal",
)


def _probe_error_indicates_confinement_denial(resp: Mapping[str, Any]) -> bool:
    """Return True only when an HTTP-200 error response reflects a sandbox/kernel denial."""
    http_status = resp.get("http_status")
    if http_status is not None and http_status != 200:
        return False
    if (
        resp.get("transport_error") is True
        or resp.get("error_code")
        or resp.get("error")
    ):
        return False
    raw_detail = str(resp.get("data") or "").strip()
    if not raw_detail:
        return False
    lowered = raw_detail.lower()
    if any(marker in lowered for marker in _NON_CONFINEMENT_ERROR_MARKERS):
        return False
    return any(marker in lowered for marker in _CONFINEMENT_KILL_MARKERS)


def run_denial_probes(
    executor: ExecuteCaller,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Run negative confinement probes (mount, ptrace, raw_socket, blocked_egress)."""
    probe_results: dict[str, dict[str, Any]] = {}
    all_denied = True
    for name, code in DENIAL_PROBES.items():
        resp = executor("python", code, timeout_seconds)
        status = resp.get("status")
        data = resp.get("data")
        if status == "success" and isinstance(data, dict):
            denied = data.get("denied") is True
        elif status == "error":
            denied = _probe_error_indicates_confinement_denial(resp)
        else:
            denied = False
        if not denied:
            all_denied = False
        probe_results[name] = {
            "status": "pass" if denied else "fail",
            "denied": denied,
            "response_status": status,
            "detail": data if isinstance(data, dict) else str(data)[:240],
        }
    return {
        "status": "pass" if all_denied else "fail",
        "probes": probe_results,
    }


def _check_userns_remap_refusal(
    executor: ExecuteCaller,
    timeout_seconds: int,
) -> dict[str, Any]:
    """On a userns-remap daemon, assert the documented clean refusal."""
    resp = executor("python", PYTHON_EVAL_CODE, timeout_seconds)
    status = resp.get("status")
    text = json.dumps(resp).lower()
    clean_refusal = status != "success" and any(
        marker in text for marker in SANDBOX_HOST_REFUSAL_MARKERS
    )
    return {
        "status": "pass" if clean_refusal else "fail",
        "mode": "userns_remap_refused" if clean_refusal else "unexpected_outcome",
        "response_status": status,
        "detail": str(resp.get("data", ""))[:300],
    }


def qualify_host(
    config: QualificationConfig,
    *,
    runner: CommandRunner = default_command_runner,
    executor: ExecuteCaller | None = None,
    audit_log_reader: AuditLogReader | None = None,
) -> dict[str, Any]:
    """Run the complete qualification matrix and return a secret-free report dict."""
    call_execute = executor or make_http_executor(config.api_url, config.token)
    read_audit = audit_log_reader or (lambda: default_audit_log_reader(runner))

    checksums = verify_profile_checksums(config.repo_root)
    docker_info = check_userns_remap(runner)
    apparmor = check_apparmor_host(config)
    apparmor_enabled = bool(apparmor.get("enabled"))

    rows: dict[str, Any] = {
        "profile_checksums": checksums,
        "userns_remap": docker_info,
        "apparmor_host_profile": apparmor,
    }

    if docker_info.get("userns_remap") is True:
        refusal = _check_userns_remap_refusal(call_execute, config.timeout_seconds)
        rows["userns_remap_refusal"] = refusal
        ok = (
            checksums["status"] == "pass"
            and docker_info["status"] == "pass"
            and refusal["status"] == "pass"
        )
        return _sanitize_value(
            {
                "schema": SCHEMA_VERSION,
                "ok": ok,
                "mode": "userns_remap",
                "host": {
                    "system": platform.system(),
                    "release": platform.release(),
                    "machine": platform.machine(),
                    "apparmor_enabled": apparmor_enabled,
                    "userns_remap": True,
                },
                "rows": rows,
            },
            config.token,
        )

    inspect_row = inspect_container_confinement(
        config, runner, apparmor_enabled=apparmor_enabled
    )
    rows["container_inspect"] = inspect_row

    raw_before_eval = read_audit()
    eval_rows = run_eval_checks(call_execute, config.timeout_seconds)
    rows.update(eval_rows)
    process_limit_row = run_process_limit_check(call_execute, config.timeout_seconds)
    rows["process_limit"] = process_limit_row
    raw_after_eval = read_audit()

    denial_probes_row = run_denial_probes(call_execute, config.timeout_seconds)
    rows["denial_probes"] = denial_probes_row
    raw_after_probes = read_audit()

    if not apparmor_enabled:
        rows["apparmor_denials"] = {
            "status": "skipped",
            "reason": "apparmor_not_enabled",
        }
    elif raw_before_eval is None or raw_after_eval is None or raw_after_probes is None:
        rows["apparmor_denials"] = {
            "status": "fail",
            "error": "kernel audit log unreadable (dmesg and journalctl -k failed)",
        }
    else:
        eval_denials = _classify_apparmor_denials(
            list(raw_before_eval),
            list(raw_after_eval),
            expected_operations=frozenset(),
        )
        probe_denials = _classify_apparmor_denials(
            list(raw_after_eval),
            list(raw_after_probes),
            expected_operations=EXPECTED_PROBE_DENIAL_OPERATIONS,
        )
        apparmor_audit_ok = (
            eval_denials["total"] == 0 and probe_denials["unexpected_count"] == 0
        )
        rows["apparmor_denials"] = {
            "status": "pass" if apparmor_audit_ok else "fail",
            "eval_phase": eval_denials,
            "probe_phase": probe_denials,
        }

    required_statuses = [
        rows["profile_checksums"]["status"],
        rows["userns_remap"]["status"],
        rows["container_inspect"]["status"],
        rows["eval_python"]["status"],
        rows["eval_javascript"]["status"],
        rows["process_limit"]["status"],
        rows["denial_probes"]["status"],
    ]
    if apparmor_enabled:
        required_statuses.append(rows["apparmor_host_profile"]["status"])
        required_statuses.append(rows["apparmor_denials"]["status"])

    ok = all(status == "pass" for status in required_statuses)
    report = {
        "schema": SCHEMA_VERSION,
        "ok": ok,
        "mode": "standard",
        "host": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "apparmor_enabled": apparmor_enabled,
            "userns_remap": False,
        },
        "rows": rows,
    }
    return _sanitize_value(report, config.token)


def _read_token(args: argparse.Namespace) -> str:
    if args.token_file:
        return Path(args.token_file).read_text(encoding="utf-8").strip()
    return os.environ.get("CODE_EXECUTOR_API_TOKEN", "").strip()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Qualify the hardened code-executor container on a Linux host."
    )
    parser.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parents[2]),
        help="Path to the repository root containing deploy/seccomp and deploy/apparmor.",
    )
    parser.add_argument(
        "--container",
        default=DEFAULT_CONTAINER,
        help="Running code-executor container name or ID.",
    )
    parser.add_argument(
        "--api-url",
        default=DEFAULT_API_URL,
        help="Base URL of the code-executor HTTP API.",
    )
    parser.add_argument(
        "--token-file",
        default="",
        help="File containing CODE_EXECUTOR_API_TOKEN (defaults to env CODE_EXECUTOR_API_TOKEN).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Per-evaluation timeout in seconds.",
    )
    parser.add_argument(
        "--expected-digest",
        default="",
        help="Optional expected sha256:<hex> image digest to verify in RepoDigests.",
    )
    parser.add_argument(
        "--expected-revision",
        default="",
        help="Optional expected org.opencontainers.image.revision commit SHA.",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Write the JSON qualification report to this path instead of stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    config = QualificationConfig(
        repo_root=Path(args.repo_root).resolve(),
        container=args.container,
        api_url=args.api_url,
        token=_read_token(args),
        timeout_seconds=max(1, args.timeout),
        expected_digest=args.expected_digest.strip(),
        expected_revision=args.expected_revision.strip(),
    )
    report = qualify_host(config)
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        Path(args.output).write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0 if report.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
