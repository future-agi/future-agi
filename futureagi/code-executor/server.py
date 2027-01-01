"""
Code Executor HTTP API Server.

Provides a simple HTTP endpoint for executing untrusted code in nsjail sandboxes.
Falls back to subprocess isolation when nsjail is not available, but only on a
server with no API token configured, which refuses every execution request with
503 executor_token_unconfigured (so never in a deployment): the fallback shares
the server's uid and pid namespace, and init's and gunicorn's
/proc/<pid>/environ keep the token after this module pops it. Init
(executor_init.py) refuses to start without nsjail when a token is set. A
fallback run is a child in its own session and private temp dir, with an empty
environment and CPU, address-space, process, file-size and open-file limits; the
session is killed when the run ends or times out. Both modes require the kernel
egress policy: public destinations on CODE_EXECUTOR_EGRESS_PORTS (80 and 443),
with internal destinations refused. By default, each nsjail run uses an
isolated empty network namespace (no outbound network) unless
CODE_EXECUTOR_ALLOW_NETWORK=true enables container-network sharing under the
nftables policy. A policy setup failure refuses execution. Fallback evals use a
dedicated unprivileged uid; the fallback does not isolate the filesystem beyond
what that uid can reach.

Every POST /execute must send "Authorization: Bearer <CODE_EXECUTOR_API_TOKEN>", the
deployment's own non-empty token; anything else answers 401
(executor_token_invalid). A server without a token answers POST /execute and
GET /readyz with 503 (executor_token_unconfigured); GET /health and GET /healthz
still report token_configured: false after verifying the egress policy. Health
probes from inside the container use the Unix socket /tmp/fa-code-executor.sock
(executor_health.py): eval code cannot open Unix sockets, and the nftables
policy gives the shared eval uid no TCP path to this server's port.

POST /execute
{
    "code": "def evaluate(...):\n    ...",
    "input_data": {"key": "value"},
    "language": "python",   # or "javascript"
    "timeout": 30,
    "raw_result": false     # optional, Python only: return main()'s own value
}

Returns:
{
    "status": "success" | "error",
    "data": <result> | <error message>
}
"""

import contextlib
import ctypes
import hmac
import importlib.util
import json
import logging
import os
import re
import secrets
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from typing import Any

import falcon
from egress_guard import EVAL_UID
from egress_guard import verify_egress as prepare_egress

EGRESS_GUARD = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "egress_guard.py"
)


# POST /execute answers only a caller that sends this deployment's API token as
# "Authorization: Bearer <token>". The token is read once, here, and removed from
# this process's environment, so no run (nsjail clears a jail's environment; the
# fallback passes FALLBACK_ENV only) and no process this server starts inherits it.
# Without a non-empty token, /execute and /readyz answer 503 with
# executor_token_unconfigured.
def _load_api_token() -> str:
    """Load the bearer token once and strip both env vars from child environments."""
    token = os.environ.pop("CODE_EXECUTOR_API_TOKEN", "") or ""
    path = os.environ.pop("CODE_EXECUTOR_API_TOKEN_FILE", "") or ""
    if token.strip():
        return token.strip()
    if not path.strip():
        return ""
    try:
        with open(path.strip(), encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


API_TOKEN_ENV = "CODE_EXECUTOR_API_TOKEN"
API_TOKEN = _load_api_token()
TOKEN_UNCONFIGURED = "executor_token_unconfigured"
TOKEN_INVALID = "executor_token_invalid"
API_TOKEN_UNSET_MESSAGE = (
    "CODE_EXECUTOR_API_TOKEN is not set on the code executor, so it runs nothing."
)
# Logged once per server process at start when there is no usable token, so the
# executor's own logs say why it refuses everything. Never includes the value.
API_TOKEN_UNSET_LOG = (
    "executor_token_unconfigured: CODE_EXECUTOR_API_TOKEN is not set, "
    "so this code executor refuses every execution request with 503. Set it "
    "to the same value on the code-executor service and every backend service, "
    "then restart them. ./bin/install and deploy/setup.sh generate it."
)
UNAUTHORIZED_MESSAGE = "Authorization: Bearer <CODE_EXECUTOR_API_TOKEN> is required."
# The subprocess fallback runs as the server's own uid in its pid namespace, where init's
# and gunicorn's /proc/<pid>/environ still hold the token (popping it above does not clear
# them), so it never runs while a token is configured. Init refuses to start without nsjail
# then; this refuses each fallback run as well.
FALLBACK_ALLOWED = not API_TOKEN
FALLBACK_REFUSED_MESSAGE = (
    "This executor has no code sandbox (nsjail), and it never runs code without one while an "
    "API token is configured. See INSTALLATION.md, Code evals and the sandbox."
)

# Check if nsjail is available
NSJAIL_PATH = shutil.which("nsjail")
NSJAIL_AVAILABLE = NSJAIL_PATH is not None
PYTHON_PATH = sys.executable
NODE_PATH = shutil.which("node")

CONFIG_DIR = os.path.join(os.path.dirname(__file__), "config")

# An executor without Node.js answers a JavaScript eval with this; the
# code-executor image has Node.js, so this comes from an executor
# CODE_EXECUTOR_URL points elsewhere.
NO_NODE_MESSAGE = (
    "JavaScript evals need Node.js, which this sandbox does not have. The "
    "code-executor service runs JavaScript as well as Python: point "
    "CODE_EXECUTOR_URL at it (in Standalone, remove CODE_EXECUTOR_URL from "
    ".env so the app uses code-executor, then run docker compose up -d)."
)

# nsjail reports that it could not build a run's jail with these lines.
NSJAIL_LAUNCH_FAILURES = (
    "Launching child process failed",
    "Couldn't launch the child process",
)
NSJAIL_FAILED = 255  # its exit code when it could not start the run
SANDBOX_UNAVAILABLE_MESSAGE = (
    "The code sandbox could not start a run on this host: nsjail could not "
    "create the run's isolated environment (its Linux namespaces). See "
    "INSTALLATION.md, Code evals and the sandbox."
)


# What the executor can see of the host settings that stop a jail from starting.
UID_MAP_PATH = "/proc/self/uid_map"
USERNS_RESTRICT_PATH = "/proc/sys/kernel/apparmor_restrict_unprivileged_userns"
APPARMOR_LABEL_PATH = "/proc/self/attr/current"
REMAP_CAUSE = (
    "Docker on this host runs with userns-remap, which puts every container inside "
    "a remapped user namespace, and code evaluations do not run there."
)
RESTRICT_CAUSE = (
    "This host restricts unprivileged user namespaces "
    "(kernel.apparmor_restrict_unprivileged_userns=1, the default on Ubuntu 23.10 "
    "and later): load the fa-code-executor AppArmor profile on the Docker host and "
    "set CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor."
)
# The launcher (executor_init.c) sets this under the files up to v1.68, which start the
# container without a profile of its own. What to do then stands in the log, where
# executor_init.py writes it at each start, and not in the answer to an evaluation.
OLD_FILES = bool(os.environ.pop("CODE_EXECUTOR_OLD_FILES", ""))


def _read_first_line(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.readline().strip()
    except OSError:
        return ""


def _host_blocker() -> str:
    """The host setting that stops this container's jails, when it is visible from inside:
    a uid map that is not the host's identity map means Docker's userns-remap; the
    user-namespace restriction counts only when the container does not run under the
    fa-code-executor profile, which lifts it. An empty string when neither shows, and
    under the old files, where the profile alone is not what is missing."""
    uid_map = _read_first_line(UID_MAP_PATH).split()
    if uid_map and uid_map != ["0", "0", "4294967295"]:
        return REMAP_CAUSE
    restricted = _read_first_line(USERNS_RESTRICT_PATH) == "1"
    if restricted and "fa-code-executor" not in _read_first_line(APPARMOR_LABEL_PATH):
        return "" if OLD_FILES else RESTRICT_CAUSE
    return ""


def _sandbox_unavailable() -> str:
    cause = _host_blocker()
    if not cause:
        return SANDBOX_UNAVAILABLE_MESSAGE
    return (
        "The code sandbox could not start a run on this host: nsjail could not "
        f"create the run's isolated environment (its Linux namespaces). {cause} "
        "See INSTALLATION.md, Code evals and the sandbox."
    )


DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 60
MB = 1024 * 1024
MAX_OUTPUT_BYTES = 1 * MB
MAX_STATUS_BYTES = 1024

# Supervisor-owned fault category contract (mirrored in
# agentic_eval/core_evals/fi_utils/sandbox.py).
FAULT_CATEGORY_HEADER = "X-Code-Executor-Fault-Category"
FAULT_LANGUAGE_HEADER = "X-Code-Executor-Language"
# Set by this supervisor (never by child output) when a Python run returned
# the user function's own value instead of the eval score envelope.
RESULT_MODE_HEADER = "X-Code-Executor-Result-Mode"
RESULT_MODE_RAW = "raw"
FAULT_CATEGORY_NONE = "none"
FAULT_CATEGORY_SCRIPT = "script"
FAULT_CATEGORY_WRAPPER = "wrapper"
FAULT_CATEGORY_TIMEOUT = "timeout"
FAULT_CATEGORY_RESOURCE = "resource"
FAULT_CATEGORY_MALFORMED = "malformed"
FAULT_CATEGORY_SETUP = "setup"

_SUPPORTED_LANGUAGES = frozenset({"python", "javascript"})
_VALID_CHILD_OUTCOMES = frozenset(
    {"success", "skip", "script_error", "wrapper_error", "resource_error"}
)


class ExecutorResult(dict):
    """Dict-compatible executor result carrying supervisor-owned fault metadata
    as attributes, independent of child stdout JSON keys."""

    def __init__(self, payload: dict, *, fault_category: str = "") -> None:
        super().__init__(payload)
        self.fault_category = fault_category


_no_start_logged_at = float("-inf")


def _could_not_start() -> ExecutorResult:
    """A run that nsjail could not start. /readyz goes on saying what it found at first,
    so the log has to say it: once a minute at most in each server process."""
    global _no_start_logged_at  # noqa: PLW0603 - when this server process last logged it
    cause = _sandbox_unavailable()
    if time.monotonic() - _no_start_logged_at >= 60:
        _no_start_logged_at = time.monotonic()
        logging.getLogger("gunicorn.error").error(
            "sandbox_unavailable: an evaluation could not be started: %s", cause
        )
    return ExecutorResult(
        {"status": "error", "data": cause}, fault_category=FAULT_CATEGORY_SETUP
    )


def _no_output_error(label: str, returncode: int, stderr: str) -> ExecutorResult:
    if any(marker in stderr for marker in NSJAIL_LAUNCH_FAILURES):
        return _could_not_start()
    return ExecutorResult(
        {"status": "error", "data": f"No output. {label}: {returncode}. {stderr}"},
        fault_category=FAULT_CATEGORY_MALFORMED,
    )


def _read_status_fd(fd: int) -> str:
    # The child has exited. Drain only what it already wrote, even if
    # another writer still has an open descriptor. A run that began has written
    # at least a newline.
    os.set_blocking(fd, False)
    chunks: list[bytes] = []
    remaining = MAX_STATUS_BYTES + 1
    while remaining > 0:
        try:
            data = os.read(fd, remaining)
        except BlockingIOError:
            break
        if not data:
            break
        chunks.append(data)
        remaining -= len(data)
    return b"".join(chunks).decode(errors="replace")


def _parse_child_outcome(status_raw: str) -> tuple[str | None, bool]:
    status_raw = status_raw.strip()
    if not status_raw:
        return None, False
    if len(status_raw) > MAX_STATUS_BYTES:
        return None, True
    try:
        parsed = json.loads(status_raw)
    except ValueError:
        return None, True
    if not isinstance(parsed, dict) or set(parsed) != {"outcome"}:
        return None, True
    outcome = parsed.get("outcome")
    if not isinstance(outcome, str) or outcome not in _VALID_CHILD_OUTCOMES:
        return None, True
    return outcome, False


def _classify_nonzero_exit(
    returncode: int, stderr: str, timeout: int
) -> ExecutorResult:
    if returncode in (-signal.SIGKILL, 128 + signal.SIGKILL):
        detail = f"Process killed (exit {returncode}). {stderr}".strip()
        return ExecutorResult(
            {"status": "error", "data": detail},
            fault_category=FAULT_CATEGORY_RESOURCE,
        )
    if returncode in (-signal.SIGXCPU, 128 + signal.SIGXCPU):
        return ExecutorResult(
            {"status": "error", "data": f"CPU time limit exceeded ({timeout}s)"},
            fault_category=FAULT_CATEGORY_TIMEOUT,
        )
    detail = f"No output. Exit: {returncode}. {stderr}".strip()
    return ExecutorResult(
        {"status": "error", "data": detail},
        fault_category=FAULT_CATEGORY_RESOURCE,
    )


def _finalize_child_result(
    returncode: int,
    stdout: str,
    stderr: str,
    status_raw: str,
    timeout: int,
) -> ExecutorResult:
    # Process/resource status wins over any JSON envelope written to stdout.
    if returncode != 0:
        return _classify_nonzero_exit(returncode, stderr, timeout)

    if len(stdout) > MAX_OUTPUT_BYTES:
        return ExecutorResult(
            {"status": "error", "data": f"Output too large ({len(stdout)} bytes)"},
            fault_category=FAULT_CATEGORY_RESOURCE,
        )

    outcome, corrupt = _parse_child_outcome(status_raw)
    if corrupt:
        return ExecutorResult(
            {"status": "error", "data": "Malformed supervisor status"},
            fault_category=FAULT_CATEGORY_MALFORMED,
        )

    if not stdout:
        if outcome == "wrapper_error":
            detail = f"Wrapper error. {stderr}".strip()
            return ExecutorResult(
                {"status": "error", "data": detail},
                fault_category=FAULT_CATEGORY_WRAPPER,
            )
        if outcome == "resource_error":
            detail = f"Resource limit exceeded. {stderr}".strip()
            return ExecutorResult(
                {"status": "error", "data": detail},
                fault_category=FAULT_CATEGORY_RESOURCE,
            )
        return ExecutorResult(
            {"status": "error", "data": f"No output. Exit: {returncode}. {stderr}"},
            fault_category=FAULT_CATEGORY_MALFORMED,
        )

    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        return ExecutorResult(
            {"status": "error", "data": f"Invalid JSON: {stdout[:200]}"},
            fault_category=FAULT_CATEGORY_MALFORMED,
        )

    if not isinstance(parsed, dict) or parsed.get("status") not in (
        "success",
        "error",
        "skip",
    ):
        return ExecutorResult(
            {"status": "error", "data": "Invalid result"},
            fault_category=FAULT_CATEGORY_MALFORMED,
        )

    # Child stdout must never supply supervisor-owned flags.
    parsed.pop("fault_category", None)
    parsed.pop("setup_error", None)

    if outcome == "wrapper_error":
        payload = (
            parsed
            if parsed["status"] == "error"
            else {"status": "error", "data": "Wrapper error"}
        )
        return ExecutorResult(payload, fault_category=FAULT_CATEGORY_WRAPPER)

    if outcome == "resource_error":
        payload = (
            parsed
            if parsed["status"] == "error"
            else {"status": "error", "data": "Resource limit exceeded"}
        )
        return ExecutorResult(payload, fault_category=FAULT_CATEGORY_RESOURCE)

    if parsed["status"] == "success":
        if "data" not in parsed:
            return ExecutorResult(
                {"status": "error", "data": "Invalid result"},
                fault_category=FAULT_CATEGORY_MALFORMED,
            )
        if outcome == "success":
            return ExecutorResult(parsed, fault_category=FAULT_CATEGORY_NONE)
        if outcome is None:
            # No supervisor confirmation (e.g. mocked subprocess in tests).
            return ExecutorResult(parsed, fault_category="")
        return ExecutorResult(
            {"status": "error", "data": "Invalid result"},
            fault_category=FAULT_CATEGORY_MALFORMED,
        )

    if parsed["status"] == "skip":
        if outcome == "skip":
            return ExecutorResult(parsed, fault_category=FAULT_CATEGORY_SCRIPT)
        return ExecutorResult(
            {"status": "error", "data": "Invalid result"},
            fault_category=FAULT_CATEGORY_MALFORMED,
        )

    if outcome == "script_error":
        return ExecutorResult(parsed, fault_category=FAULT_CATEGORY_SCRIPT)
    return ExecutorResult(parsed, fault_category=FAULT_CATEGORY_MALFORMED)


def _set_response_header(resp: Any, name: str, value: str) -> None:
    setter = getattr(resp, "set_header", None)
    if callable(setter):
        setter(name, value)


def _output_limit_mb() -> int:
    """MAX_OUTPUT_BYTES in the whole MB nsjail's --rlimit_fsize takes, rounded up:
    0 would stop every write a run makes, its result included."""
    return (MAX_OUTPUT_BYTES + MB - 1) // MB


# Fallback (no nsjail) limits, the same budget the nsjail flags below set.
# RLIMIT_NPROC counts every process and thread of this uid (the server's own
# included), so it bounds what a run can fork rather than being per run.
FALLBACK_MAX_PROCESSES = int(os.environ.get("CODE_EXECUTOR_MAX_PROCESSES", "64"))
FALLBACK_MAX_FILE_BYTES = 1 * MB
FALLBACK_MAX_OPEN_FILES = 64
FALLBACK_PYTHON_AS_MB = 1024  # nltk/numpy/scipy reserve lots of VM
# node 22 maps about 730 MB before it runs anything and needs about 1088 MB to use its
# 64 MB heap (--max-old-space-size); under 512 MB it aborts at start. In the
# jail its environment is empty, so glibc gives each busy thread (libuv pool, V8
# workers) its own 64 MB malloc arena: measured peak about 1385 MB.
FALLBACK_NODE_AS_MB = 1536
# The child's whole environment. Numeric libraries otherwise start one thread
# per CPU and run into RLIMIT_NPROC.
FALLBACK_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
    "MALLOC_ARENA_MAX": "2",
}


def _egress_ports_setting() -> tuple:
    value = os.environ.get("CODE_EXECUTOR_EGRESS_PORTS") or "80,443"
    try:
        ports = tuple(int(port) for port in value.split(","))
    except ValueError:
        ports = ()
    if not ports or not all(0 < port < 65536 for port in ports):
        raise ValueError(
            f"CODE_EXECUTOR_EGRESS_PORTS must list TCP ports, comma-separated: {value!r}"
        )
    return ports


def _landlock_abi() -> int:
    """This kernel's Landlock ABI, 0 without Landlock."""
    if not sys.platform.startswith("linux"):
        return 0
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    # landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION)
    abi = libc.syscall(ctypes.c_long(444), None, ctypes.c_long(0), ctypes.c_long(1))
    return int(max(abi, 0))


# One port policy for BOTH modes. Landlock remains defense in depth; it is
# not the address boundary and its absence never permits unrestricted egress.
FALLBACK_EGRESS_PORTS = _egress_ports_setting()
LANDLOCK_TCP_RULES = _landlock_abi() >= 4


def _prepare_network() -> dict | None:
    try:
        prepare_egress(FALLBACK_EGRESS_PORTS)
    except Exception:  # noqa: BLE001 - egress boundary: fail closed without exposing kernel/config diagnostics
        # Deliberately omit exception text, config values and child output.
        logging.getLogger(__name__).error("EGRESS_POLICY_UNAVAILABLE")
        return {
            "status": "error",
            "error_code": "EGRESS_POLICY_UNAVAILABLE",
            "data": "Cannot apply eval network policy",
        }
    return None


def _network_command(argv: list) -> list:
    return [PYTHON_PATH, "-I", EGRESS_GUARD] + argv


# Sets the limits (never above an inherited hard limit) and, unless its port
# list is "-", allows TCP connections to those ports only and no TCP listening
# (Landlock), then execs the run. A launcher process instead of preexec_fn,
# which is unsafe in this threaded server. Only Linux must honour every limit
# (macOS rejects RLIMIT_AS, for local runs of this file). Syscall numbers are
# those of x86_64 and arm64.
_LIMITS_LAUNCHER = """\
import os, resource, sys
names = ("RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_NPROC", "RLIMIT_FSIZE", "RLIMIT_NOFILE", "RLIMIT_CORE")
for name, value in zip(names, sys.argv[1:7]):
    limit = getattr(resource, name)
    hard = resource.getrlimit(limit)[1]
    value = int(value) if hard == resource.RLIM_INFINITY else min(int(value), hard)
    try:
        resource.setrlimit(limit, (value, value))
    except (ValueError, OSError):
        if sys.platform.startswith("linux"):
            raise
if sys.argv[7] != "-":
    import ctypes, struct
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    def check(result, name):
        if result < 0:
            raise OSError(ctypes.get_errno(), name)
        return result
    def syscall(number, *args):
        args = [a if isinstance(a, bytes) else ctypes.c_long(a) for a in args]
        return check(libc.syscall(ctypes.c_long(number), *args), f"syscall {number}")
    BIND_TCP, CONNECT_TCP, RULE_NET_PORT = 1, 2, 2
    # landlock_create_ruleset: handled_access_fs 0, handled_access_net
    attr = struct.pack("QQ", 0, BIND_TCP | CONNECT_TCP)
    ruleset = syscall(444, attr, len(attr), 0)
    for port in sys.argv[7].split(","):
        # landlock_add_rule
        syscall(445, ruleset, RULE_NET_PORT, struct.pack("QQ", CONNECT_TCP, int(port)), 0)
    no_new_privs = [ctypes.c_ulong(value) for value in (1, 0, 0, 0)]
    check(libc.prctl(ctypes.c_int(38), *no_new_privs), "prctl")  # PR_SET_NO_NEW_PRIVS
    syscall(446, ruleset, 0)  # landlock_restrict_self
    os.close(ruleset)
os.execv(sys.argv[8], sys.argv[8:])
"""


JAIL_SCRIPTS_DIR = "/sandbox/scripts"


def _write_run_script(script: str, suffix: str) -> str:
    """Write one run's script to a new file of its own with an unguessable name.
    _jail_mounts binds only that file into the run's jail, so no other run sees it.
    It is private to the server's uid when evals share that uid, as they do here."""
    os.makedirs(JAIL_SCRIPTS_DIR, exist_ok=True)
    path = os.path.join(JAIL_SCRIPTS_DIR, f"eval_{secrets.token_hex(16)}{suffix}")
    mode = 0o600 if os.geteuid() == EVAL_UID else 0o644

    def opener(name, flags):
        # "x" already asks for O_CREAT | O_EXCL; never follow a planted link.
        return os.open(name, flags | os.O_NOFOLLOW, mode)

    with open(path, "x", opener=opener) as handle:
        handle.write(script)
    return path


def _allow_network_setting() -> bool:
    """Whether nsjail runs may attach to the container network (-N).

    Disabled by default (preserving network namespace isolation) unless
    CODE_EXECUTOR_ALLOW_NETWORK is explicitly enabled.
    """
    raw = (os.environ.get("CODE_EXECUTOR_ALLOW_NETWORK") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


# Seccomp policy (kafel) passed to nsjail on every run so evaluated code cannot
# create a new user or network namespace via unshare/setns/clone/clone3.
# Returning ENOSYS (38) for clone3 (SYSCALL[435] on amd64 & aarch64) lets glibc
# fall back to clone, where CLONE_NEWUSER | CLONE_NEWNET (0x50000000) is denied
# with EPERM (1) while regular thread and child-process creation continues to work.
# Nor may it use the kernel's keyrings, which are not a run's own.
_NSJAIL_SECCOMP_POLICY = (
    "POLICY eval_sandbox { "
    "ERRNO(1) { unshare, setns, add_key, request_key, keyctl, "
    "clone { (clone_flags & 0x50000000) != 0 } }, "
    "ERRNO(38) { SYSCALL[435] } "
    "} "
    "USE eval_sandbox DEFAULT ALLOW"
)


def _nsjail_command(
    limits: list, command: list, script_path: str, jail_script: str
) -> list:
    """Build an nsjail argv with confinement limits, single-script mounts, and command."""
    return [
        NSJAIL_PATH,
        "-Mo",
        "-Q",
        *limits,
        "--user",
        str(EVAL_UID),
        "--group",
        str(EVAL_UID),
        *_jail_mounts(script_path, jail_script),
        "--",
    ] + command


TERMINATION_LOG = "/dev/termination-log"


def _jail_mounts(script_path: str, jail_script: str) -> list:
    """nsjail flags for one run's file system. The root is the container's, read only.
    The run gets its own empty /tmp and /dev/shm, a scripts directory that holds only
    its own script (bound read only), and a /proc with two files: the kernel refuses a
    fresh procfs over the container's masked /proc, and the container's /proc, which the
    root bind would bring in, shows the server and the other runs, which share a uid.
    The two say what processor and how much memory the machine has, and nothing of a
    process. /proc/stat stays out: it counts what the whole machine does.
    Under the old files the run gets a small /dev of its own and two empty folders in
    /sys, as the files of this release see to by themselves."""
    covers: list[str] = []
    executor_dir = os.path.dirname(os.path.abspath(__file__))
    for name in ("server.py", "executor_init.py", "executor_health.py"):
        source = os.path.join(executor_dir, name)
        if os.path.exists(source):
            covers += ["-R", f"/dev/null:/sandbox/{name}"]
            cache = importlib.util.cache_from_source(source)
            if os.path.exists(cache):
                relative_cache = os.path.relpath(cache, executor_dir)
                covers += ["-R", f"/dev/null:/sandbox/{relative_cache}"]
    if os.path.isdir(CONFIG_DIR):
        covers += ["-m", "none:/sandbox/config:tmpfs:size=4096,mode=0555"]
    if OLD_FILES:
        covers += ["-m", "none:/dev:tmpfs:size=65536,mode=0755"]
        for name in ("null", "zero", "full", "random", "urandom"):
            covers += ["-R", f"/dev/{name}"]
        for folder in ("/sys/fs/cgroup", "/sys/firmware"):
            if os.path.isdir(folder):
                covers += ["-m", f"none:{folder}:tmpfs:size=4096,mode=0555"]
    elif os.path.exists(TERMINATION_LOG):
        # Kubernetes puts this file into the container, for the container's last words.
        # Nothing here writes to it.
        covers += ["-R", f"/dev/null:{TERMINATION_LOG}"]
    return [
        "-R",
        "/",
        *covers,
        "-m",
        "none:/tmp:tmpfs:size=16777216",  # -T takes a mount point only
        "-m",
        "none:/dev/shm:tmpfs:size=16777216",
        "-m",
        f"none:{JAIL_SCRIPTS_DIR}:tmpfs:size=65536",
        "-R",
        f"{script_path}:{jail_script}",
        "--disable_proc",
        "-m",
        "none:/proc:tmpfs:size=4096",
        "-R",
        "/proc/cpuinfo",
        "-R",
        "/proc/meminfo",
        "-D",
        "/tmp",
        "-E",
        "TMPDIR=/tmp",
        "-E",
        "HOME=/tmp",
        "--seccomp_string",
        _NSJAIL_SECCOMP_POLICY,
    ]


def _execute_python_nsjail(
    code: str, input_data: dict, timeout: int, *, raw_result: bool = False
) -> ExecutorResult:
    """Execute Python code inside nsjail sandbox."""
    refusal = _prepare_network()
    if refusal is not None:
        return ExecutorResult(refusal, fault_category=FAULT_CATEGORY_SETUP)

    jail_script = f"{JAIL_SCRIPTS_DIR}/run.py"
    script_path = None
    status_r, status_w = os.pipe()
    status_w_open = True

    try:
        script = _build_python_script(
            code, input_data, status_fd=status_w, raw_result=raw_result
        )
        script_path = _write_run_script(script, ".py")
        cmd = _nsjail_command(
            [
                "--rlimit_as",
                "1024",  # 1 GB virtual address space (nltk/numpy/scipy reserve lots of VM)
                "--rlimit_cpu",
                str(timeout),  # CPU time limit
                "--rlimit_fsize",
                str(
                    _output_limit_mb()
                ),  # File writes: the limit, rounded up to whole MB
                "--rlimit_nofile",
                "64",  # Max open files (needs more for network)
                "--rlimit_nproc",
                str(FALLBACK_MAX_PROCESSES),  # Process/thread budget
                "--time_limit",
                str(timeout),  # Wall clock limit
                "--pass_fd",
                str(status_w),
                *(
                    ["-N"] if _allow_network_setting() else ["--iface_no_lo"]
                ),  # Share ONLY the network protected by prepare_egress.
            ],
            _network_command([PYTHON_PATH, "-I", jail_script]),
            script_path,
            jail_script,
        )

        try:
            stdout, stderr, returncode, overflowed = _run_nsjail_bounded(
                cmd,
                timeout=timeout + 5,  # nsjail has its own timeout
                pass_fds=(status_w,),
            )
        finally:
            os.close(status_w)
            status_w_open = False

        return _finalize_jail_output(
            returncode, stdout, stderr, overflowed, status_r, timeout
        )

    except subprocess.TimeoutExpired:
        return ExecutorResult(
            {"status": "error", "data": f"Execution timed out ({timeout}s)"},
            fault_category=FAULT_CATEGORY_TIMEOUT,
        )
    except Exception as e:
        return ExecutorResult(
            {"status": "error", "data": f"Sandbox error: {e}"},
            fault_category=FAULT_CATEGORY_WRAPPER,
        )
    finally:
        if status_w_open:
            os.close(status_w)
        os.close(status_r)
        if script_path is not None:
            with contextlib.suppress(OSError):
                os.remove(script_path)


def _sandbox_required(message: str) -> dict:
    return {"status": "error", "error_code": "SANDBOX_REQUIRED", "data": message}


def _kill_session(pid: int) -> None:
    """Kill everything the run left in its session (start_new_session)."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _run_nsjail_bounded(
    cmd: list,
    timeout: int,
    *,
    cwd: str | None = None,
    max_output_bytes: int | None = None,
    pass_fds: tuple[int, ...] = (),
) -> tuple[str, str, int, bool]:
    """Run ``cmd`` draining stdout and stderr under one combined byte budget.

    Stops reading and terminates and reaps the child's process group as soon as
    ``len(stdout) + len(stderr)`` exceeds ``max_output_bytes`` (defaulting to
    ``MAX_OUTPUT_BYTES``), or when ``timeout`` expires, so a noisy child cannot
    exhaust worker memory before collection completes.
    """
    budget = MAX_OUTPUT_BYTES if max_output_bytes is None else max_output_bytes
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        close_fds=True,
        pass_fds=pass_fds,
        start_new_session=True,
    )
    assert proc.stdout is not None and proc.stderr is not None

    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
    selector.register(proc.stderr, selectors.EVENT_READ, "stderr")

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    total_bytes = 0
    overflowed = False
    deadline = time.monotonic() + timeout

    try:
        while selector.get_map() and not overflowed:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)
            events = selector.select(timeout=remaining)
            if not events:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)
            for key, _ in events:
                read_size = min(65536, budget - total_bytes + 1)
                try:
                    chunk = os.read(key.fd, read_size)
                except InterruptedError:
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    stream = proc.stdout if key.data == "stdout" else proc.stderr
                    stream.close()
                    continue
                total_bytes += len(chunk)
                if total_bytes > budget:
                    overflowed = True
                    break
                if key.data == "stdout":
                    stdout_chunks.append(chunk)
                else:
                    stderr_chunks.append(chunk)

        if not overflowed:
            remaining = max(0.0, deadline - time.monotonic())
            proc.wait(timeout=remaining)
    finally:
        selector.close()
        for stream in (proc.stdout, proc.stderr):
            if not stream.closed:
                stream.close()
        _kill_session(proc.pid)
        proc.wait()

    stdout = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    return stdout, stderr, proc.returncode, overflowed


def _read_capped(stream, limit: int) -> str:
    stream.seek(0)
    return stream.read(limit).decode(errors="replace")


def _finalize_jail_output(
    returncode: int,
    stdout: str,
    stderr: str,
    overflowed: bool,
    status_r: int,
    timeout: int,
) -> ExecutorResult:
    """Classify a completed nsjail run under output-budget, launch, and status gates."""
    if overflowed or (
        returncode == 0 and len(stdout.encode("utf-8")) >= MAX_OUTPUT_BYTES
    ):
        return ExecutorResult(
            {"status": "error", "data": "Output too large"},
            fault_category=FAULT_CATEGORY_RESOURCE,
        )
    stripped_stdout = stdout.strip()
    stripped_stderr = stderr.strip()[:500]
    if not stripped_stdout and any(
        marker in stripped_stderr for marker in NSJAIL_LAUNCH_FAILURES
    ):
        return _no_output_error("Exit code", returncode, stripped_stderr)
    status_raw = _read_status_fd(status_r)
    if returncode == NSJAIL_FAILED and not status_raw and not stripped_stdout:
        # nsjail's own end: a run that ends with the same number had begun.
        return _could_not_start()
    return _finalize_child_result(
        returncode,
        stripped_stdout,
        stripped_stderr,
        status_raw,
        timeout,
    )


def _run_contained(
    argv: list,
    script: str | Callable[[int], str],
    suffix: str,
    timeout: int,
    address_space_mb: int,
) -> ExecutorResult:
    """Run one eval without nsjail and return its parsed JSON result.

    The script, the run's cwd, HOME and TMPDIR live in a private temp dir that
    is removed afterwards. Output goes to unlinked temp files, so RLIMIT_FSIZE
    caps it, the server never buffers more than MAX_OUTPUT_BYTES, and the run
    cannot swap them for something else.
    """
    if not FALLBACK_ALLOWED:
        return ExecutorResult(
            _sandbox_required(FALLBACK_REFUSED_MESSAGE),
            fault_category=FAULT_CATEGORY_SETUP,
        )
    refusal = _prepare_network()
    if refusal is not None:
        return ExecutorResult(refusal, fault_category=FAULT_CATEGORY_SETUP)
    run_dir = tempfile.mkdtemp(prefix="eval-")
    status_r, status_w = os.pipe()
    status_w_open = True
    try:
        rendered = script(status_w) if callable(script) else script
        script_path = os.path.join(run_dir, f"eval{suffix}")
        with open(script_path, "w") as f:
            f.write(rendered)
        os.chmod(script_path, 0o444)
        if os.geteuid() != EVAL_UID:
            os.chown(run_dir, EVAL_UID, EVAL_UID)
        limits = [
            timeout,  # RLIMIT_CPU, seconds
            address_space_mb * MB,  # RLIMIT_AS
            FALLBACK_MAX_PROCESSES,  # RLIMIT_NPROC
            FALLBACK_MAX_FILE_BYTES,  # RLIMIT_FSIZE
            FALLBACK_MAX_OPEN_FILES,  # RLIMIT_NOFILE
            0,  # RLIMIT_CORE
        ]
        with (
            tempfile.TemporaryFile(dir=run_dir) as out,
            tempfile.TemporaryFile(dir=run_dir) as err,
        ):
            proc = subprocess.Popen(
                [PYTHON_PATH, "-I", "-c", _LIMITS_LAUNCHER]
                + [str(limit) for limit in limits]
                + [
                    # DNS may fall back from UDP to TCP. nftables still limits
                    # port 53 to the exact resolv.conf resolver destinations.
                    ",".join(str(port) for port in sorted({53, *FALLBACK_EGRESS_PORTS}))
                    if LANDLOCK_TCP_RULES
                    else "-"
                ]
                + _network_command(argv + [script_path]),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                cwd=run_dir,
                env={**FALLBACK_ENV, "HOME": run_dir, "TMPDIR": run_dir},
                close_fds=True,
                # Init already runs the server under EVAL_UID without extra groups;
                # non-root callers cannot re-assert setuid/setgid when already that uid.
                user=None if os.geteuid() == EVAL_UID else EVAL_UID,
                group=None if os.geteuid() == EVAL_UID else EVAL_UID,
                extra_groups=None if os.geteuid() == EVAL_UID else [],
                pass_fds=(status_w,),
                start_new_session=True,
            )
            os.close(status_w)
            status_w_open = False
            try:
                returncode = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return ExecutorResult(
                    {"status": "error", "data": f"Timed out ({timeout}s)"},
                    fault_category=FAULT_CATEGORY_TIMEOUT,
                )
            finally:
                # Also on success: nothing the run started may outlive it.
                _kill_session(proc.pid)
                proc.wait()
            stdout = _read_capped(out, MAX_OUTPUT_BYTES + 1).strip()
            stderr = _read_capped(err, 4096).strip()[:500]
            printed_bytes = os.fstat(out.fileno()).st_size
            status_raw = _read_status_fd(status_r)

        if returncode == 0 and printed_bytes >= MAX_OUTPUT_BYTES:
            return ExecutorResult(
                {"status": "error", "data": "Output too large"},
                fault_category=FAULT_CATEGORY_RESOURCE,
            )
        return _finalize_child_result(returncode, stdout, stderr, status_raw, timeout)
    except Exception as e:
        return ExecutorResult(
            {"status": "error", "data": f"Error: {e}"},
            fault_category=FAULT_CATEGORY_WRAPPER,
        )
    finally:
        if status_w_open:
            os.close(status_w)
        os.close(status_r)
        shutil.rmtree(run_dir, ignore_errors=True)


def _execute_python_fallback(
    code: str, input_data: dict, timeout: int, *, raw_result: bool = False
) -> ExecutorResult:
    """Fallback: execute Python code in a contained subprocess without nsjail."""
    return _run_contained(
        [PYTHON_PATH, "-I"],
        lambda fd: _build_python_script(
            code, input_data, status_fd=fd, raw_result=raw_result
        ),
        ".py",
        timeout,
        FALLBACK_PYTHON_AS_MB,
    )


def _execute_javascript(code: str, input_data: dict, timeout: int) -> ExecutorResult:
    """Execute JavaScript code in nsjail (or fallback subprocess)."""
    if not NODE_PATH:
        # The backend shows users this exact text, which it keeps a copy of
        # (sandbox.EXECUTOR_NO_NODE_MESSAGE, compared in the tests).
        return ExecutorResult(
            {"status": "error", "data": NO_NODE_MESSAGE, "setup_error": True},
            fault_category=FAULT_CATEGORY_SETUP,
        )

    if not NSJAIL_AVAILABLE:
        return _run_contained(
            [NODE_PATH, "--max-old-space-size=64"],
            lambda fd: _build_js_script(code, input_data, status_fd=fd),
            ".js",
            timeout,
            FALLBACK_NODE_AS_MB,
        )

    refusal = _prepare_network()
    if refusal is not None:
        return ExecutorResult(refusal, fault_category=FAULT_CATEGORY_SETUP)

    jail_script = f"{JAIL_SCRIPTS_DIR}/run.js"
    script_path = None
    status_r, status_w = os.pipe()
    status_w_open = True

    try:
        script = _build_js_script(code, input_data, status_fd=status_w)
        script_path = _write_run_script(script, ".js")
        cmd = _nsjail_command(
            [
                "--rlimit_as",
                str(FALLBACK_NODE_AS_MB),  # node needs it to start and use its heap
                "--rlimit_cpu",
                str(timeout),
                "--rlimit_fsize",
                str(
                    _output_limit_mb()
                ),  # File writes: the limit, rounded up to whole MB
                "--rlimit_nofile",
                "64",
                "--rlimit_nproc",
                str(FALLBACK_MAX_PROCESSES),
                "--time_limit",
                str(timeout),
                "--pass_fd",
                str(status_w),
                *(
                    ["-N"] if _allow_network_setting() else ["--iface_no_lo"]
                ),  # Share ONLY the network protected by prepare_egress.
            ],
            _network_command([NODE_PATH, "--max-old-space-size=64", jail_script]),
            script_path,
            jail_script,
        )

        try:
            stdout, stderr, returncode, overflowed = _run_nsjail_bounded(
                cmd,
                timeout=timeout + 5,
                cwd="/tmp",
                pass_fds=(status_w,),
            )
        finally:
            os.close(status_w)
            status_w_open = False

        return _finalize_jail_output(
            returncode, stdout, stderr, overflowed, status_r, timeout
        )

    except subprocess.TimeoutExpired:
        return ExecutorResult(
            {"status": "error", "data": f"Timed out ({timeout}s)"},
            fault_category=FAULT_CATEGORY_TIMEOUT,
        )
    except Exception as e:
        return ExecutorResult(
            {"status": "error", "data": f"Error: {e}"},
            fault_category=FAULT_CATEGORY_WRAPPER,
        )
    finally:
        if status_w_open:
            os.close(status_w)
        os.close(status_r)
        if script_path is not None:
            with contextlib.suppress(OSError):
                os.remove(script_path)


def _build_python_script(
    code: str,
    input_data: dict,
    status_fd: int | None = None,
    *,
    raw_result: bool = False,
) -> str:
    """Build self-contained Python eval script.

    With raw_result, a successful run returns the user function's own value
    (for dataset Python-code columns) instead of the eval score envelope.
    """
    input_json = json.dumps(input_data, default=str)
    return f"""
import inspect
import json
import os
import sys

def _make_status_reporter(fd):
    sent = False
    try:
        if fd is not None:
            os.write(fd, b"\\n")  # the run has begun
    except OSError:
        pass
    def report(outcome):
        nonlocal sent
        if sent or fd is None:
            return
        sent = True
        try:
            os.write(fd, json.dumps({{"outcome": outcome}}).encode())
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
    return report

def main():
    report_status = _make_status_reporter({status_fd!r})
    try:
        input_data = json.loads({repr(input_json)})
        import typing, math, re, collections, datetime, itertools, functools
        exec_globals = {{
            "__builtins__": __builtins__,
            **vars(typing),
            "math": math,
            "re": re,
            "collections": collections,
            "datetime": datetime,
            "itertools": itertools,
            "functools": functools,
        }}
    except Exception as e:
        report_status("wrapper_error")
        print(json.dumps({{"status": "error", "data": f"Wrapper error: {{e}}"}}))
        return

    user_code = {repr(code)}

    try:
        exec(user_code, exec_globals)
    except MemoryError as e:
        report_status("resource_error")
        print(json.dumps({{"status": "error", "data": f"Runtime error: {{e}}"}}))
        return
    except Exception as e:
        report_status("script_error")
        print(json.dumps({{"status": "error", "data": f"Compilation error: {{e}}"}}))
        return

    fn = exec_globals.get("evaluate") or exec_globals.get("main")
    if not callable(fn):
        report_status("script_error")
        print(json.dumps({{"status": "error", "data": "Must define evaluate() or main()"}}))
        return

    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.keys())
        std = {{
            "input": None,
            "output": None,
            "expected": None,
            "context": {{"row": dict(input_data)}},
        }}
        call_args = {{}}
        for p in params:
            if p == "kwargs" or p.startswith("**"):
                continue
            call_args[p] = input_data.get(p, std.get(p))
        for k, v in input_data.items():
            if k not in call_args:
                call_args[k] = v
    except Exception as e:
        report_status("wrapper_error")
        print(json.dumps({{"status": "error", "data": f"Preparation error: {{e}}"}}))
        return

    try:
        result = fn(**call_args)
    except MemoryError as e:
        report_status("resource_error")
        print(json.dumps({{"status": "error", "data": f"Runtime error: {{e}}"}}))
        return
    except Exception as e:
        report_status("script_error")
        print(json.dumps({{"status": "error", "data": f"Runtime error: {{e}}"}}))
        return

    try:
        if {bool(raw_result)!r}:
            envelope = json.dumps({{"status": "success", "data": result}}, default=str)
            report_status("success")
            print(envelope)
        elif isinstance(result, dict):
            normalized = dict(result)
            if "score" in normalized:
                normalized["result"] = normalized.pop("score")
            envelope = json.dumps({{"status": "success", "data": normalized}}, default=str)
            report_status("success")
            print(envelope)
        elif isinstance(result, bool):
            envelope = json.dumps(
                {{"status": "success", "data": {{"result": float(result), "reason": "bool"}}}}
            )
            report_status("success")
            print(envelope)
        elif isinstance(result, (int, float)):
            envelope = json.dumps(
                {{
                    "status": "success",
                    "data": {{"result": float(min(max(result, 0), 1)), "reason": "numeric"}},
                }}
            )
            report_status("success")
            print(envelope)
        elif result is None:
            envelope = json.dumps({{"status": "skip", "data": None}})
            report_status("skip")
            print(envelope)
        else:
            envelope = json.dumps(
                {{
                    "status": "success",
                    "data": {{"result": float(bool(result)), "reason": str(result)[:200]}},
                }}
            )
            report_status("success")
            print(envelope)
    except MemoryError as e:
        report_status("resource_error")
        print(json.dumps({{"status": "error", "data": f"Runtime error: {{e}}"}}))
    except Exception as e:
        report_status("wrapper_error")
        print(json.dumps({{"status": "error", "data": f"Serialization error: {{e}}"}}))

if __name__ == "__main__":
    main()
"""


def _build_js_script(code: str, input_data: dict, status_fd: int | None = None) -> str:
    """Build JS eval script."""
    input_json = json.dumps(input_data, default=str)
    code_json = json.dumps(code)
    status_fd_js = "null" if status_fd is None else str(int(status_fd))

    return f"""'use strict';
(() => {{
    const _fs = require('fs');
    const _write = process.stdout.write.bind(process.stdout);
    const _stringify = JSON.stringify;
    const _statusFd = {status_fd_js};
    try {{
        if (_statusFd !== null) _fs.writeSync(_statusFd, "\\n");  // the run has begun
    }} catch (e) {{}}
    let _statusSent = false;
    const _reportStatus = (outcome) => {{
        if (_statusSent || _statusFd === null) return;
        _statusSent = true;
        try {{
            _fs.writeSync(_statusFd, _stringify({{outcome}}));
        }} catch (e) {{}}
        try {{
            _fs.closeSync(_statusFd);
        }} catch (e) {{}}
    }};

    let inputData;
    try {{
        inputData = JSON.parse({json.dumps(input_json)});
    }} catch (e) {{
        _reportStatus("wrapper_error");
        _write(_stringify({{status: "error", data: "Preparation error: " + (e && e.message ? e.message : String(e))}}) + "\\n");
        return;
    }}

    const _userCode = {code_json};
    let _runner;
    try {{
        // new Function sees globals only, so the names Node gives a script file
        // (require and the rest) are passed on. The jail, not a missing name,
        // is what contains the run.
        _runner = new Function(
            'inputData',
            '__marker',
            'require',
            'module',
            'exports',
            '__filename',
            '__dirname',
            '"use strict";\\n' + _userCode
                + '\\n;if (typeof evaluate === "function") return {{ [__marker]: true, found: true, value: evaluate(inputData) }};'
                + '\\nif (typeof main === "function") return {{ [__marker]: true, found: true, value: main(inputData) }};'
                + '\\nreturn {{ [__marker]: true, found: false }};'
        );
    }} catch (e) {{
        _reportStatus("script_error");
        _write(_stringify({{status: "error", data: "Compilation error: " + (e && e.message ? e.message : String(e))}}) + "\\n");
        return;
    }}

    const _MARKER = Symbol('eval_outcome');
    let _outcome;
    try {{
        _outcome = _runner.call(module.exports, inputData, _MARKER, require, module, exports, __filename, __dirname);
    }} catch (e) {{
        _reportStatus("script_error");
        _write(_stringify({{status: "error", data: "Runtime error: " + (e && e.message ? e.message : String(e))}}) + "\\n");
        return;
    }}

    if (!_outcome || _outcome[_MARKER] !== true || !_outcome.found) {{
        _reportStatus("script_error");
        _write(_stringify({{status: "error", data: "Must define evaluate() or main()"}}) + "\\n");
        return;
    }}

    try {{
        const result = _outcome.value;
        if (result === undefined || result === null) {{
            const env = _stringify({{status: "skip", data: null}});
            _reportStatus("skip");
            _write(env + "\\n");
            return;
        }}
        let normalized = result;
        if (typeof result === 'object' && !Array.isArray(result) && 'score' in result) {{
            normalized = Object.assign({{}}, result);
            normalized.result = normalized.score;
            delete normalized.score;
        }}
        const env = _stringify({{status: "success", data: normalized}});
        _reportStatus("success");
        _write(env + "\\n");
    }} catch (e) {{
        _reportStatus("wrapper_error");
        _write(_stringify({{status: "error", data: "Serialization error: " + (e && e.message ? e.message : String(e))}}) + "\\n");
    }}
}})();
"""


# ── Falcon HTTP API ──


def _api_token_unset() -> bool:
    return not API_TOKEN


def _token_matches(authorization: str | None) -> bool:
    if not API_TOKEN:
        return False
    scheme, _, presented = (authorization or "").strip().partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(
        presented.strip().encode("utf-8", "replace"),
        API_TOKEN.encode("utf-8"),
    )


def _authorized(req) -> bool:
    """True when the request carries the deployment's bearer token."""
    return _token_matches(req.get_header("Authorization"))


def _refusal(authorization: str | None) -> tuple[str, str, str] | None:
    """(HTTP status, error code, message) when /execute refuses a caller."""
    if not API_TOKEN:
        return (
            "503 Service Unavailable",
            TOKEN_UNCONFIGURED,
            API_TOKEN_UNSET_MESSAGE,
        )
    if not _token_matches(authorization):
        return (
            "401 Unauthorized",
            TOKEN_INVALID,
            UNAUTHORIZED_MESSAGE,
        )
    return None


class ExecuteResource:
    def on_post(self, req, resp):
        refused = _refusal(req.get_header("Authorization"))
        if refused is not None:
            status, refusal, message = refused
            resp.status = status
            if refusal == TOKEN_INVALID:
                resp.set_header("WWW-Authenticate", "Bearer")
            resp.media = {
                "status": "error",
                "error": refusal,
                "error_code": refusal,
                "data": message,
            }
            return
        try:
            body = req.bounded_stream.read()
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
        except (json.JSONDecodeError, Exception) as e:
            _set_response_header(resp, FAULT_CATEGORY_HEADER, FAULT_CATEGORY_WRAPPER)
            resp.media = {"status": "error", "data": f"Invalid request: {e}"}
            return

        code = data.get("code") or ""
        raw_input = data.get("input_data")
        input_data = {} if raw_input is None else raw_input
        raw_language = data.get("language", "python")
        language = raw_language.strip().lower() if isinstance(raw_language, str) else ""
        try:
            timeout = int(data.get("timeout") or DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
        timeout = max(1, min(timeout, MAX_TIMEOUT))
        # Raw results are a Python-only mode; anything but a literal true is off.
        raw_result = data.get("raw_result") is True and language == "python"

        if not isinstance(code, str) or not code.strip():
            _set_response_header(resp, FAULT_CATEGORY_HEADER, FAULT_CATEGORY_WRAPPER)
            resp.media = {"status": "error", "data": "No code provided"}
            return

        if not isinstance(input_data, dict):
            _set_response_header(resp, FAULT_CATEGORY_HEADER, FAULT_CATEGORY_WRAPPER)
            resp.media = {
                "status": "error",
                "data": "Invalid request: input_data must be an object",
            }
            return

        if language not in _SUPPORTED_LANGUAGES:
            _set_response_header(resp, FAULT_CATEGORY_HEADER, FAULT_CATEGORY_WRAPPER)
            resp.media = {
                "status": "error",
                "data": f"Unsupported language: {raw_language}",
            }
            return

        start = time.time()

        result: object
        if language == "javascript":
            result = _execute_javascript(code, input_data, timeout)
        elif NSJAIL_AVAILABLE:
            result = (
                _execute_python_nsjail(code, input_data, timeout, raw_result=True)
                if raw_result
                else _execute_python_nsjail(code, input_data, timeout)
            )
        else:
            result = (
                _execute_python_fallback(code, input_data, timeout, raw_result=True)
                if raw_result
                else _execute_python_fallback(code, input_data, timeout)
            )

        if isinstance(result, ExecutorResult):
            fault_category = result.fault_category
            payload = dict(result)
        elif isinstance(result, dict):
            payload = dict(result)
            payload.pop("fault_category", None)
            fault_category = (
                "" if payload.get("status") == "success" else FAULT_CATEGORY_MALFORMED
            )
        else:
            # The run's stdout parsed as JSON, but not as a result object.
            payload = {"status": "error", "data": "Invalid result"}
            fault_category = FAULT_CATEGORY_MALFORMED

        payload.pop("fault_category", None)
        if fault_category:
            _set_response_header(resp, FAULT_CATEGORY_HEADER, fault_category)
        _set_response_header(resp, FAULT_LANGUAGE_HEADER, language)
        if raw_result and payload.get("status") == "success":
            # The supervisor, not child output, confirms the raw-result mode.
            _set_response_header(resp, RESULT_MODE_HEADER, RESULT_MODE_RAW)

        elapsed = time.time() - start
        payload["execution_time"] = round(elapsed, 3)

        resp.media = payload


_EXTRA_MODULE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)*$")


def _check_extra_modules_importable() -> list[str]:
    """Return any modules from CODE_EVAL_EXTRA_MODULES that cannot be imported.

    The variable does not widen what an eval may import: the jail is the
    boundary, and anything installed in this image is importable. It lists the
    modules an operator's evals depend on, so /health reports 503 (and the
    container turns unhealthy) when one of them is not installed in the image.
    """
    raw = os.environ.get("CODE_EVAL_EXTRA_MODULES", "").strip()
    if not raw:
        return []

    missing: list[str] = []
    for token in raw.split(","):
        name = token.strip()
        if not name:
            continue
        if not _EXTRA_MODULE_NAME_RE.match(name):
            missing.append(name)
            continue
        try:
            spec = importlib.util.find_spec(name)
        except Exception:  # noqa: BLE001 - a broken parent package is "missing", not a crash at boot
            spec = None
        if spec is None:
            missing.append(name)
    return missing


_MISSING_EXTRA_MODULES = _check_extra_modules_importable()
if _MISSING_EXTRA_MODULES:
    logging.getLogger("gunicorn.error").error(
        "CODE_EVAL_EXTRA_MODULES lists modules that are not installed in the "
        "code-executor image: %s; /health returns 503 until they are installed. "
        "Evals that do not need them run",
        ", ".join(_MISSING_EXTRA_MODULES),
    )


class HealthResource:
    def __init__(self, modules=True):
        self.modules = modules

    def on_get(self, req, resp):
        refusal = _prepare_network()
        if refusal is not None:
            resp.status = getattr(falcon, "HTTP_503", "503 Service Unavailable")
            resp.media = refusal
            return
        if self.modules and _MISSING_EXTRA_MODULES:
            resp.status = getattr(falcon, "HTTP_503", "503 Service Unavailable")
            resp.media = {
                "status": "error",
                "missing_extra_modules": _MISSING_EXTRA_MODULES,
            }
            return
        resp.media = {
            "status": "ok",
            # A capability flag, never the binary path: the Setup screen shows
            # LIMITED when JavaScript evals cannot run.
            "node": NODE_PATH is not None,
            "token_configured": bool(API_TOKEN),
        }


# There once a run has worked in this container, for all its server processes. In the
# server's own /tmp, which no run sees. It holds the mark that executor_init.py gave this
# start: what an earlier start, or somebody else, has left at this place does not count.
A_RUN_HAS_WORKED = "/tmp/fa-code-executor.a-run-has-worked"
THIS_START = os.environ.pop("CODE_EXECUTOR_START", "")
_a_run_has_worked_here = False


def _noted_that_a_run_has_worked() -> bool:
    try:
        with open(A_RUN_HAS_WORKED, encoding="ascii") as note:
            return note.read(64) == THIS_START
    except (OSError, ValueError):
        return False


def _note_that_a_run_has_worked() -> None:
    global _a_run_has_worked_here  # noqa: PLW0603 - known once by each server process
    _a_run_has_worked_here = True
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    with contextlib.suppress(OSError):
        with open(os.open(A_RUN_HAS_WORKED, flags, 0o600), "w") as note:
            note.write(THIS_START)


def _sandbox_works() -> bool:
    """Whether a run can start on this host, found out by one. Asked again until it has
    worked once, and then no more: a server process that takes the place of another one
    under full load must not make the container look unready."""
    if _a_run_has_worked_here or _noted_that_a_run_has_worked():
        return True
    if not NSJAIL_AVAILABLE:
        return False
    result = _execute_python_nsjail("def evaluate():\n    return 1", {}, 5)
    if result.get("status") != "success":
        logging.getLogger("gunicorn.error").error(
            "sandbox_unavailable: not ready, because no evaluation can run here: %s",
            result.get("data"),
        )
        return False
    _note_that_a_run_has_worked()
    return True


class ReadyResource:
    """Ready to run code: a token is configured, the egress policy verifies, and a run
    has worked. Without the last a rolling update would replace an executor that works
    with one on a host where no run can start. A missing module on the operator's list
    is no cause: all other evals run, and /health and the log name it."""

    def on_get(self, req, resp):
        if not API_TOKEN:
            resp.status = "503 Service Unavailable"
            resp.media = {
                "status": TOKEN_UNCONFIGURED,
                "token_configured": False,
            }
            return
        refusal = _prepare_network()
        if refusal is not None:
            resp.status = getattr(falcon, "HTTP_503", "503 Service Unavailable")
            resp.media = refusal
            return
        if not _sandbox_works():
            resp.status = getattr(falcon, "HTTP_503", "503 Service Unavailable")
            resp.media = {"status": "sandbox_unavailable", "token_configured": True}
            return
        resp.media = {"status": "ok", "token_configured": True}


app = falcon.App()
app.add_route("/execute", ExecuteResource())
app.add_route("/health", HealthResource())
# For a check that starts the container again, which brings no missing module.
app.add_route("/healthz", HealthResource(modules=False))
app.add_route("/readyz", ReadyResource())

if _api_token_unset():
    # gunicorn's error log, so the line sits next to gunicorn's own in
    # `docker compose logs code-executor`.
    logging.getLogger("gunicorn.error").error(API_TOKEN_UNSET_LOG)
