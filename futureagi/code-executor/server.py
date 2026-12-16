"""
Code Executor HTTP API Server.

Provides a simple HTTP endpoint for executing untrusted code in nsjail sandboxes.
Each nsjail run sees its own script directory only, at /sandbox, never the
scripts of other runs in the same container. Falls back to subprocess isolation when nsjail is not available: each run is a
child in its own session and private temp dir, with an empty environment and
CPU, address-space, process, file-size and open-file limits; the session is
killed when the run ends or times out. Where the kernel has Landlock network
rules (Linux 6.7+), a run may open TCP connections only to
CODE_EXECUTOR_EGRESS_PORTS (80 and 443) and listen on none; elsewhere it
reaches every port the server can. The fallback does not isolate the
filesystem beyond what the server's own (unprivileged) user can reach.
Concurrent runs share that user, and a process that starts a session of its
own outlives its run (RLIMIT_NPROC caps how many can).

Every POST /execute must carry `Authorization: Bearer <CODE_EXECUTOR_API_TOKEN>`
(the backend and the workers send it). A missing or wrong token gets 401
executor_token_invalid. With no token configured the server runs nothing: every
call gets 503 executor_token_unconfigured. The token is read once at start,
from CODE_EXECUTOR_API_TOKEN or else from the file CODE_EXECUTOR_API_TOKEN_FILE
names, and both are removed from the environment, so runs never inherit them.
GET /health, /healthz and /readyz need no token; /readyz answers 503 while no
token is configured.

POST /execute
{
    "code": "def evaluate(...):\n    ...",
    "input_data": {"key": "value"},
    "language": "python",   # or "javascript"
    "timeout": 30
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
import json
import os
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from typing import Any

import falcon

# Check if nsjail is available
NSJAIL_PATH = shutil.which("nsjail")
NSJAIL_AVAILABLE = NSJAIL_PATH is not None
PYTHON_PATH = sys.executable
NODE_PATH = shutil.which("node")

CONFIG_DIR = os.path.join(os.path.dirname(__file__), "config")

# Each nsjail run writes its script, which holds the run's code and input rows,
# into a private directory of its own (random name, mode 0700) under
# RUN_BASE_DIR, removed when the run ends. The jail sees the container's root
# read-only, with that one directory mounted over JAIL_SANDBOX_DIR. RUN_BASE_DIR
# lies under JAIL_SANDBOX_DIR, so the directories of other runs in this
# container (other gunicorn workers, possibly another organization's run) are
# not visible inside the jail.
JAIL_SANDBOX_DIR = "/sandbox"
RUN_BASE_DIR = os.path.join(JAIL_SANDBOX_DIR, "runs")

# Standalone's built-in sandbox (the standalone image) ships no Node.js; its
# nsjail executor, the `sandbox` compose profile, does.
NO_NODE_MESSAGE = (
    "JavaScript evals need Node.js, which this sandbox does not have. In "
    "Standalone, set COMPOSE_PROFILES=sandbox in .env and run "
    "docker compose up -d: the nsjail sandbox it adds runs them."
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


def _read_status_fd(fd: int) -> str:
    # The child has exited. Drain only what it already wrote, even if
    # another writer still has an open descriptor.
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
    return b"".join(chunks).decode(errors="replace").strip()


def _parse_child_outcome(status_raw: str) -> tuple[str | None, bool]:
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


# Fallback (no nsjail) limits, the same budget the nsjail flags below set.
# RLIMIT_NPROC counts every process and thread of this uid (the server's own
# included), so it bounds what a run can fork rather than being per run.
FALLBACK_MAX_PROCESSES = int(os.environ.get("CODE_EXECUTOR_MAX_PROCESSES", "64"))
FALLBACK_MAX_FILE_BYTES = 1 * MB
FALLBACK_MAX_OPEN_FILES = 64
FALLBACK_PYTHON_AS_MB = 1024  # nltk/numpy/scipy reserve lots of VM
FALLBACK_NODE_AS_MB = 512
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


def _load_api_token() -> str:
    """The bearer token /execute requires, or "" when none is configured.

    Taken out of the environment, so neither nsjail nor a fallback run (which
    get an environment of their own anyway) can inherit it. The file form is
    for a server started with a scrubbed environment (the Standalone image's
    sandbox, deploy/standalone/supervisord.conf).
    """
    token = os.environ.pop("CODE_EXECUTOR_API_TOKEN", "") or ""
    path = os.environ.pop("CODE_EXECUTOR_API_TOKEN_FILE", "") or ""
    if not token.strip() and path:
        try:
            with open(path, encoding="utf-8") as f:
                token = f.read()
        except OSError:
            token = ""
    return token.strip()


API_TOKEN = _load_api_token()

TOKEN_INVALID = "executor_token_invalid"
TOKEN_UNCONFIGURED = "executor_token_unconfigured"
_REFUSALS = {
    TOKEN_INVALID: (
        "401 Unauthorized",
        "Missing or wrong bearer token: send Authorization: Bearer "
        "<CODE_EXECUTOR_API_TOKEN>.",
    ),
    TOKEN_UNCONFIGURED: (
        "503 Service Unavailable",
        "CODE_EXECUTOR_API_TOKEN is not set on the code executor, so it runs nothing.",
    ),
}


def _refusal(authorization) -> str | None:
    """Why a request with this Authorization header may not run, or None.

    The token is compared as bytes in constant time; a header that is not a
    Bearer token, or whose bytes differ, is refused the same way.
    """
    if not API_TOKEN:
        return TOKEN_UNCONFIGURED
    scheme, _, presented = (authorization or "").strip().partition(" ")
    if scheme.lower() != "bearer":
        return TOKEN_INVALID
    if not hmac.compare_digest(
        presented.strip().encode("utf-8", "replace"), API_TOKEN.encode("utf-8")
    ):
        return TOKEN_INVALID
    return None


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
    return max(abi, 0)


# TCP ports a fallback run may connect to. It shares the server's network, so
# it would otherwise reach the Temporal dev server (7233, no authentication),
# Postgres, ClickHouse, Redis, object storage, the API and the gateway.
FALLBACK_EGRESS_PORTS = _egress_ports_setting()
# Landlock's TCP rules came with ABI 4 (Linux 6.7). Without them a fallback
# run reaches every port.
LANDLOCK_TCP_RULES = _landlock_abi() >= 4


def _egress_ports() -> list | None:
    """The ports runs may connect to; None when they reach every one."""
    if NSJAIL_AVAILABLE or not LANDLOCK_TCP_RULES:
        return None
    return list(FALLBACK_EGRESS_PORTS)


def _warn_if_egress_is_open() -> None:
    if not NSJAIL_AVAILABLE and not LANDLOCK_TCP_RULES:
        print(
            "code-executor: this kernel has no Landlock network rules (Linux "
            "6.7+), so code evals can connect to every port this container can",
            file=sys.stderr,
        )


_warn_if_egress_is_open()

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


@contextlib.contextmanager
def _private_run_dir() -> Iterator[str]:
    """A new directory for one nsjail run's files, removed when the run ends
    (also on timeout or error)."""
    os.makedirs(RUN_BASE_DIR, mode=0o700, exist_ok=True)
    run_dir = tempfile.mkdtemp(prefix="run-", dir=RUN_BASE_DIR)  # mode 0700
    try:
        yield run_dir
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def _write_script(run_dir: str, name: str, script: str) -> str:
    """Write the run's script into its directory; return its path in the jail."""
    with open(os.path.join(run_dir, name), "w") as f:
        f.write(script)
    return f"{JAIL_SANDBOX_DIR}/{name}"


def _allow_network_setting() -> bool:
    """Whether nsjail runs may share the pod network (-N).

    Disabled by default so user eval code runs inside an isolated network
    namespace (CLONE_NEWNET, loopback only) and has no network path to
    internal datastores, DB proxies, or cloud metadata endpoints.
    """
    raw = (os.environ.get("CODE_EXECUTOR_ALLOW_NETWORK") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


# Seccomp policy (kafel) passed to nsjail on every run so evaluated code cannot
# create a new user or network namespace via unshare/setns/clone/clone3.
# Returning ENOSYS (38) for clone3 (SYSCALL[435] on amd64 & aarch64) lets glibc
# fall back to clone, where CLONE_NEWUSER | CLONE_NEWNET (0x50000000) is denied
# with EPERM (1) while regular thread and child-process creation continues to work.
_NSJAIL_SECCOMP_POLICY = (
    "POLICY eval_sandbox { "
    "ERRNO(1) { unshare, setns, clone { (clone_flags & 0x50000000) != 0 } }, "
    "ERRNO(38) { SYSCALL[435] } "
    "} "
    "USE eval_sandbox DEFAULT ALLOW"
)


def _nsjail_command(run_dir: str, limits: list, argv: list) -> list:
    """nsjail's command line for one run: `limits` are its rlimit and time
    flags, `argv` the interpreter command run inside the jail."""
    network_flags = ["-N"] if _allow_network_setting() else []
    return [
        NSJAIL_PATH,
        "-Mo",  # Standalone once mode
        "-Q",  # Really quiet (only fatal logs)
        *limits,
        *network_flags,
        "--seccomp_string",
        _NSJAIL_SECCOMP_POLICY,
        "-R",
        "/",  # Bind-mount root read-only
        # -T takes a destination path only (no :size=...); -m mounts a sized
        # tmpfs at /tmp so temp files, cwd and HOME stay writable on the
        # read-only root.
        "-m",
        "none:/tmp:tmpfs:size=16777216",
        # After "/" and over it: the jail's /sandbox is this run's directory
        # alone, read-only, which hides RUN_BASE_DIR and every other run's
        # directory in it.
        "-R",
        f"{run_dir}:{JAIL_SANDBOX_DIR}",
        "-D",
        "/tmp",
        "-E",
        "TMPDIR=/tmp",
        "-E",
        "HOME=/tmp",
        "--",
        *argv,
    ]


def _execute_python_nsjail(code: str, input_data: dict, timeout: int) -> dict:
    """Execute Python code inside nsjail sandbox."""
    status_r, status_w = os.pipe()
    status_w_open = True
    try:
        script = _build_python_script(code, input_data, status_fd=status_w)
        with _private_run_dir() as run_dir:
            cmd = _nsjail_command(
                run_dir,
                [
                    "--rlimit_as",
                    "1024",  # 1 GB virtual address space (nltk/numpy/scipy reserve lots of VM)
                    "--rlimit_cpu",
                    str(timeout),  # CPU time limit
                    "--rlimit_fsize",
                    "1",  # 1 MB file writes
                    "--rlimit_nofile",
                    "64",  # Max open files (needs more for network)
                    "--rlimit_nproc",
                    str(FALLBACK_MAX_PROCESSES),  # Process/thread budget
                    "--time_limit",
                    str(timeout),  # Wall clock limit
                    "--pass_fd",
                    str(status_w),
                ],
                [PYTHON_PATH, "-I", _write_script(run_dir, "eval.py", script)],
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

        if overflowed:
            return ExecutorResult(
                {
                    "status": "error",
                    "data": f"Output too large (exceeded {MAX_OUTPUT_BYTES} bytes)",
                },
                fault_category=FAULT_CATEGORY_RESOURCE,
            )

        status_raw = _read_status_fd(status_r)
        return _finalize_child_result(
            returncode,
            stdout.strip(),
            stderr.strip()[:500],
            status_raw,
            timeout,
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


def _run_contained(
    argv: list,
    script: str | Callable[[int], str],
    suffix: str,
    timeout: int,
    address_space_mb: int,
) -> dict:
    """Run one eval without nsjail and return its parsed JSON result.

    The script, the run's cwd, HOME and TMPDIR live in a private temp dir that
    is removed afterwards. Output goes to unlinked temp files, so RLIMIT_FSIZE
    caps it, the server never buffers more than MAX_OUTPUT_BYTES, and the run
    cannot swap them for something else.
    """
    run_dir = tempfile.mkdtemp(prefix="eval-")
    status_r, status_w = os.pipe()
    status_w_open = True
    try:
        rendered = script(status_w) if callable(script) else script
        script_path = os.path.join(run_dir, f"eval{suffix}")
        with open(script_path, "w") as f:
            f.write(rendered)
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
                    ",".join(str(port) for port in FALLBACK_EGRESS_PORTS)
                    if LANDLOCK_TCP_RULES
                    else "-"
                ]
                + argv
                + [script_path],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                cwd=run_dir,
                env={**FALLBACK_ENV, "HOME": run_dir, "TMPDIR": run_dir},
                close_fds=True,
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
            status_raw = _read_status_fd(status_r)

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


def _execute_python_fallback(code: str, input_data: dict, timeout: int) -> dict:
    """Fallback: execute Python code in a contained subprocess without nsjail."""
    return _run_contained(
        [PYTHON_PATH, "-I"],
        lambda fd: _build_python_script(code, input_data, status_fd=fd),
        ".py",
        timeout,
        FALLBACK_PYTHON_AS_MB,
    )


def _execute_javascript(code: str, input_data: dict, timeout: int) -> dict:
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

    status_r, status_w = os.pipe()
    status_w_open = True
    try:
        script = _build_js_script(code, input_data, status_fd=status_w)
        with _private_run_dir() as run_dir:
            cmd = _nsjail_command(
                run_dir,
                [
                    "--rlimit_as",
                    "512",
                    "--rlimit_cpu",
                    str(timeout),
                    "--rlimit_nofile",
                    "64",
                    "--rlimit_nproc",
                    str(FALLBACK_MAX_PROCESSES),
                    "--time_limit",
                    str(timeout),
                    "--pass_fd",
                    str(status_w),
                ],
                [
                    NODE_PATH,
                    "--max-old-space-size=64",
                    _write_script(run_dir, "eval.js", script),
                ],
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

        if overflowed:
            return ExecutorResult(
                {
                    "status": "error",
                    "data": f"Output too large (exceeded {MAX_OUTPUT_BYTES} bytes)",
                },
                fault_category=FAULT_CATEGORY_RESOURCE,
            )

        status_raw = _read_status_fd(status_r)
        return _finalize_child_result(
            returncode,
            stdout.strip(),
            stderr.strip()[:500],
            status_raw,
            timeout,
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


def _build_python_script(
    code: str, input_data: dict, status_fd: int | None = None
) -> str:
    """Build self-contained Python eval script."""
    input_json = json.dumps(input_data, default=str)
    return f"""
import inspect
import json
import os
import sys

def _make_status_reporter(fd):
    sent = False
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
        if isinstance(result, dict):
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
        _runner = new Function(
            'inputData',
            '__marker',
            _userCode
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
        _outcome = _runner(inputData, _MARKER);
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


class ExecuteResource:
    def on_post(self, req, resp):
        refusal = _refusal(req.get_header("Authorization"))
        if refusal:
            status, message = _REFUSALS[refusal]
            resp.status = status
            if refusal == TOKEN_INVALID:
                resp.set_header("WWW-Authenticate", "Bearer")
            resp.media = {"status": "error", "error": refusal, "data": message}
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
            result = _execute_python_nsjail(code, input_data, timeout)
        else:
            result = _execute_python_fallback(code, input_data, timeout)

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

        elapsed = time.time() - start
        payload["execution_time"] = round(elapsed, 3)

        resp.media = payload


class HealthResource:
    def on_get(self, req, resp):
        resp.media = {
            "status": "ok",
            "nsjail": NSJAIL_AVAILABLE,
            "python": PYTHON_PATH,
            "node": NODE_PATH,
            # null: runs can connect to every port.
            "egress_ports": _egress_ports(),
            "network_isolated": NSJAIL_AVAILABLE and not _allow_network_setting(),
            # false: every /execute call is refused (503).
            "token_configured": bool(API_TOKEN),
        }


class ReadyResource:
    """Ready to run code: a token is configured. Says nothing about it."""

    def on_get(self, req, resp):
        if not API_TOKEN:
            resp.status = "503 Service Unavailable"
        resp.media = {
            "status": "ok" if API_TOKEN else TOKEN_UNCONFIGURED,
            "token_configured": bool(API_TOKEN),
        }


app = falcon.App()
app.add_route("/execute", ExecuteResource())
app.add_route("/health", HealthResource())
app.add_route("/healthz", HealthResource())
app.add_route("/readyz", ReadyResource())
