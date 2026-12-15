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
import logging
import os
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator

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

# Fallback (no nsjail) limits, the same budget the nsjail flags below set.
# RLIMIT_NPROC counts every process and thread of this uid (the server's own
# included), so it bounds what a run can fork rather than being per run.
FALLBACK_MAX_PROCESSES = int(os.environ.get("CODE_EXECUTOR_MAX_PROCESSES", "64"))
# Linux exempts real uid 0 from RLIMIT_NPROC, so nsjail runs must map to a
# non-zero uid/gid (default 65534:65534) so the process cap is actually enforced.
_raw_jail_uid = int(os.environ.get("CODE_EXECUTOR_JAIL_UID", "65534"))
_raw_jail_gid = int(os.environ.get("CODE_EXECUTOR_JAIL_GID", "65534"))
NSJAIL_RUN_UID = _raw_jail_uid if _raw_jail_uid > 0 else 65534
NSJAIL_RUN_GID = _raw_jail_gid if _raw_jail_gid > 0 else 65534
CGROUPV2_MOUNT = os.environ.get("CODE_EXECUTOR_CGROUPV2_MOUNT", "/sys/fs/cgroup")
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
    path = os.path.join(run_dir, name)
    with open(path, "w") as f:
        f.write(script)
    if os.geteuid() == 0:
        try:
            os.chown(run_dir, NSJAIL_RUN_UID, NSJAIL_RUN_GID)
            os.chown(path, NSJAIL_RUN_UID, NSJAIL_RUN_GID)
        except OSError:
            pass
    return f"{JAIL_SANDBOX_DIR}/{name}"


def _ensure_cgroupv2_pids_ready(mount: str) -> bool:
    """Return True only when ``mount`` can accept per-jail cgroup v2 pids limits
    without failing with EBUSY (e.g. root cgroup still containing server PIDs)."""
    controllers = os.path.join(mount, "cgroup.controllers")
    if not (os.path.isfile(controllers) and os.access(mount, os.W_OK)):
        return False
    try:
        with open(controllers) as f:
            if "pids" not in f.read().split():
                return False
    except OSError:
        return False

    subtree_control = os.path.join(mount, "cgroup.subtree_control")
    try:
        if os.path.isfile(subtree_control):
            with open(subtree_control) as f:
                if "pids" in f.read().split():
                    return True
            # If the cgroup still contains live processes (such as the server),
            # enabling +pids directly would fail with EBUSY unless we move them
            # into a leaf cgroup first.
            procs_path = os.path.join(mount, "cgroup.procs")
            if os.path.isfile(procs_path):
                with open(procs_path) as f:
                    pids = [p.strip() for p in f.read().splitlines() if p.strip()]
                if pids:
                    leaf = os.path.join(mount, "server")
                    os.makedirs(leaf, exist_ok=True)
                    leaf_procs = os.path.join(leaf, "cgroup.procs")
                    for pid in pids:
                        with open(leaf_procs, "w") as lf:
                            lf.write(pid)
            with open(subtree_control, "w") as sf:
                sf.write("+pids")
            with open(subtree_control) as f:
                return "pids" in f.read().split()
    except OSError as exc:
        logging.warning(
            "cgroup v2 pids delegation unavailable at %s (%s); relying on non-root RLIMIT_NPROC",
            mount,
            exc,
        )
        return False
    return True


def _cgroupv2_pids_flags() -> list[str]:
    """Return per-jail cgroup v2 pids limit flags when cgroup v2 pids is ready."""
    if not _ensure_cgroupv2_pids_ready(CGROUPV2_MOUNT):
        return []
    return [
        "--use_cgroupv2",
        "--cgroupv2_mount",
        CGROUPV2_MOUNT,
        "--cgroup_pids_max",
        str(FALLBACK_MAX_PROCESSES),
    ]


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
# Returning ENOSYS (38) for clone3 lets glibc fall back to clone, where
# CLONE_NEWUSER | CLONE_NEWNET (0x50000000) is denied with EPERM (1) while
# regular thread and child-process creation continues to work.
_NSJAIL_SECCOMP_POLICY = (
    "POLICY eval_sandbox { "
    "ERRNO(1) { unshare, setns, clone { (flags & 0x50000000) != 0 } }, "
    "ERRNO(38) { clone3 } "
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
        # Map inside:outside explicitly to a real non-root uid/gid so the kernel
        # enforces RLIMIT_NPROC (skipped for kernel uid 0) and chowned run_dir
        # files remain readable inside the jail.
        "-u",
        f"{NSJAIL_RUN_UID}:{NSJAIL_RUN_UID}",
        "-g",
        f"{NSJAIL_RUN_GID}:{NSJAIL_RUN_GID}",
        *_cgroupv2_pids_flags(),
        *limits,
        *network_flags,
        "--seccomp_string",
        _NSJAIL_SECCOMP_POLICY,
        "-R",
        "/",  # Bind-mount root read-only
        "-T",
        "/tmp:size=16777216",  # Writable tmpfs at /tmp (16MB)
        # After "/" and over it: the jail's /sandbox is this run's directory
        # alone, read-only, which hides RUN_BASE_DIR and every other run's
        # directory in it.
        "-R",
        f"{run_dir}:{JAIL_SANDBOX_DIR}",
        "--",
        *argv,
    ]


def _execute_python_nsjail(code: str, input_data: dict, timeout: int) -> dict:
    """Execute Python code inside nsjail sandbox."""
    script = _build_python_script(code, input_data)

    try:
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
                ],
                [PYTHON_PATH, "-I", _write_script(run_dir, "eval.py", script)],
            )

            stdout, stderr, returncode, overflowed = _run_nsjail_bounded(
                cmd,
                timeout=timeout + 5,  # nsjail has its own timeout
            )

        if overflowed:
            return {
                "status": "error",
                "data": f"Output too large (exceeded {MAX_OUTPUT_BYTES} bytes)",
            }

        stdout = stdout.strip()
        if not stdout:
            stderr = stderr.strip()[:500]
            return {
                "status": "error",
                "data": f"No output. Exit code: {returncode}. {stderr}",
            }

        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return {"status": "error", "data": f"Invalid JSON: {stdout[:200]}"}

    except subprocess.TimeoutExpired:
        return {"status": "error", "data": f"Execution timed out ({timeout}s)"}
    except Exception as e:
        return {"status": "error", "data": f"Sandbox error: {e}"}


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
                    key.fileobj.close()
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
    return stream.read(limit).decode("utf-8", errors="replace")


def _run_contained(
    argv: list, script: str, suffix: str, timeout: int, address_space_mb: int
) -> dict:
    """Run one eval without nsjail and return its parsed JSON result.

    The script, the run's cwd, HOME and TMPDIR live in a private temp dir that
    is removed afterwards. Output goes to unlinked temp files, so RLIMIT_FSIZE
    caps it, the server never buffers more than MAX_OUTPUT_BYTES, and the run
    cannot swap them for something else.
    """
    run_dir = tempfile.mkdtemp(prefix="eval-")
    try:
        script_path = os.path.join(run_dir, f"eval{suffix}")
        with open(script_path, "w") as f:
            f.write(script)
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
                start_new_session=True,
            )
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return {"status": "error", "data": f"Timed out ({timeout}s)"}
            finally:
                # Also on success: nothing the run started may outlive it.
                _kill_session(proc.pid)
                proc.wait()
            stdout = _read_capped(out, MAX_OUTPUT_BYTES + 1).strip()
            stderr = _read_capped(err, 4096).strip()[:500]

        if not stdout:
            return {
                "status": "error",
                "data": f"No output. Exit: {proc.returncode}. {stderr}",
            }
        if len(stdout) > MAX_OUTPUT_BYTES:
            return {"status": "error", "data": "Output too large"}
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return {"status": "error", "data": f"Invalid JSON: {stdout[:200]}"}
    except Exception as e:
        return {"status": "error", "data": f"Error: {e}"}
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def _execute_python_fallback(code: str, input_data: dict, timeout: int) -> dict:
    """Fallback: execute Python code in a contained subprocess without nsjail."""
    return _run_contained(
        [PYTHON_PATH, "-I"],
        _build_python_script(code, input_data),
        ".py",
        timeout,
        FALLBACK_PYTHON_AS_MB,
    )


def _execute_javascript(code: str, input_data: dict, timeout: int) -> dict:
    """Execute JavaScript code in nsjail (or fallback subprocess)."""
    if not NODE_PATH:
        # The backend shows users this exact text, which it keeps a copy of
        # (sandbox.EXECUTOR_NO_NODE_MESSAGE, compared in the tests).
        return {"status": "error", "data": NO_NODE_MESSAGE, "setup_error": True}

    script = _build_js_script(code, input_data)
    if not NSJAIL_AVAILABLE:
        return _run_contained(
            [NODE_PATH, "--max-old-space-size=64"],
            script,
            ".js",
            timeout,
            FALLBACK_NODE_AS_MB,
        )

    try:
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
                ],
                [
                    NODE_PATH,
                    "--max-old-space-size=64",
                    _write_script(run_dir, "eval.js", script),
                ],
            )

            stdout, stderr, returncode, overflowed = _run_nsjail_bounded(
                cmd,
                timeout=timeout + 5,
                cwd="/tmp",
            )

        if overflowed:
            return {
                "status": "error",
                "data": f"Output too large (exceeded {MAX_OUTPUT_BYTES} bytes)",
            }

        stdout = stdout.strip()
        if not stdout:
            stderr = stderr.strip()[:500]
            return {
                "status": "error",
                "data": f"No output. Exit: {returncode}. {stderr}",
            }

        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return {"status": "error", "data": f"Invalid JSON: {stdout[:200]}"}

    except subprocess.TimeoutExpired:
        return {"status": "error", "data": f"Timed out ({timeout}s)"}
    except Exception as e:
        return {"status": "error", "data": f"Error: {e}"}


def _build_python_script(code: str, input_data: dict) -> str:
    """Build self-contained Python eval script."""
    input_json = json.dumps(input_data, default=str)
    return f"""
import json, sys, inspect

def main():
    input_data = json.loads({repr(input_json)})

    # User code
    # Pre-import common modules so user code can reference them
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
    user_code = {repr(code)}

    try:
        exec(user_code, exec_globals)
    except Exception as e:
        print(json.dumps({{"status": "error", "data": f"Compilation error: {{e}}"}}))
        return

    fn = exec_globals.get("evaluate") or exec_globals.get("main")
    if not callable(fn):
        print(json.dumps({{"status": "error", "data": "Must define evaluate() or main()"}}))
        return

    try:
        # Auto-provide standard eval args
        sig = inspect.signature(fn)
        params = list(sig.parameters.keys())
        std = {{"input": None, "output": None, "expected": None, "context": {{"row": dict(input_data)}}}}
        call_args = {{}}
        for p in params:
            if p == "kwargs" or p.startswith("**"):
                continue
            call_args[p] = input_data.get(p, std.get(p))
        for k, v in input_data.items():
            if k not in call_args:
                call_args[k] = v

        result = fn(**call_args)

        if isinstance(result, dict):
            if "score" in result:
                result["result"] = result.pop("score")
            print(json.dumps({{"status": "success", "data": result}}, default=str))
        elif isinstance(result, bool):
            print(json.dumps({{"status": "success", "data": {{"result": float(result), "reason": "bool"}}}}))
        elif isinstance(result, (int, float)):
            print(json.dumps({{"status": "success", "data": {{"result": float(min(max(result, 0), 1)), "reason": "numeric"}}}}))
        elif result is None:
            print(json.dumps({{"status": "skip", "data": None}}))
        else:
            print(json.dumps({{"status": "success", "data": {{"result": float(bool(result)), "reason": str(result)[:200]}}}}))
    except Exception as e:
        print(json.dumps({{"status": "error", "data": f"Runtime error: {{e}}"}}))

if __name__ == "__main__":
    main()
"""


def _build_js_script(code: str, input_data: dict) -> str:
    """Build JS eval script."""
    input_json = json.dumps(input_data, default=str)
    return f"""'use strict';
const inputData = {input_json};

{code}

try {{
    let result;
    if (typeof evaluate === 'function') result = evaluate(inputData);
    else if (typeof main === 'function') result = main(inputData);
    else {{ console.log(JSON.stringify({{status: "error", data: "Must define evaluate() or main()"}})); process.exit(0); }}

    if (result !== undefined && result !== null) {{
        if (typeof result === 'object' && 'score' in result) {{ result.result = result.score; delete result.score; }}
        console.log(JSON.stringify({{status: "success", data: result}}));
    }} else {{
        console.log(JSON.stringify({{status: "skip", data: null}}));
    }}
}} catch (e) {{
    console.log(JSON.stringify({{status: "error", data: "Runtime error: " + e.message}}));
}}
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
            resp.media = {"status": "error", "data": f"Invalid request: {e}"}
            return

        code = data.get("code") or ""
        input_data = data.get("input_data") or {}
        language = data.get("language", "python")
        try:
            timeout = int(data.get("timeout") or DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
        timeout = max(1, min(timeout, MAX_TIMEOUT))

        if not isinstance(code, str) or not code.strip():
            resp.media = {"status": "error", "data": "No code provided"}
            return

        start = time.time()

        if language == "javascript":
            result = _execute_javascript(code, input_data, timeout)
        elif NSJAIL_AVAILABLE:
            result = _execute_python_nsjail(code, input_data, timeout)
        else:
            result = _execute_python_fallback(code, input_data, timeout)
        if not isinstance(result, dict):
            # The run's stdout parsed as JSON, but not as a result object.
            result = {"status": "error", "data": "Invalid result"}

        elapsed = time.time() - start
        result["execution_time"] = round(elapsed, 3)

        resp.media = result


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
