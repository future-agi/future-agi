"""
Code Executor HTTP API Server.

Provides a simple HTTP endpoint for executing untrusted code in nsjail sandboxes.
Falls back to subprocess isolation when nsjail is not available, but only on a
server with no API token configured, which answers every request 503 (so never in
a deployment): the fallback shares the server's uid and pid namespace, and init's
and gunicorn's /proc/<pid>/environ keep the token after this module pops it.
Init (executor_init.py) refuses to start without nsjail when a token is set. A
fallback run is a child in its own session and private temp dir, with an empty environment and
CPU, address-space, process, file-size and open-file limits; the session is
killed when the run ends or times out. Both modes require the kernel egress
policy: public destinations on CODE_EXECUTOR_EGRESS_PORTS (80 and 443), with
internal destinations refused. A policy setup failure refuses execution.
Fallback evals use a dedicated unprivileged uid; the fallback does not isolate
the filesystem beyond what that uid can reach.
Concurrent runs share that user, and a process that starts a session of its
own outlives its run (RLIMIT_NPROC caps how many can).

Every POST /execute must send "Authorization: Bearer <CODE_EXECUTOR_API_TOKEN>", the
deployment's own token; anything else answers 401 UNAUTHORIZED. A server without a
token of at least 32 characters answers every request, /health and /ready included,
503 API_TOKEN_UNSET. Health probes from inside the container use the Unix socket
/tmp/fa-code-executor.sock (executor_health.py): eval code cannot open Unix sockets, and the
nftables policy gives the shared eval uid no TCP path to this server's port.

POST /execute
{
    "code": "def evaluate(...):\n    ...",
    "input_data": {"key": "value"},
    "language": "python",   # or "javascript"
    "timeout": 30,
    "network": "egress",         # optional; "egress" (default) or "none"
    "require_sandbox": false,    # optional; true never falls back to the shared-user subprocess
    "max_output_bytes": 65536,   # optional; only lowers this run's output limit
    "memory_mb": 512             # optional; only lowers this run's address-space limit
}

"network": "none" runs the jail with an empty network namespace and no nftables egress
policy; like every other run it still execs through egress_guard's inner seccomp filter.
Either "none" or require_sandbox makes the run an isolated run: Python only, nsjail only
(a missing or failing nsjail answers error_code SANDBOX_REQUIRED), and customer code
defines main(**inputs) whose value comes back as text in {"result": <text>}. Such a run's
result is written by the runner's parent process after the customer's code has ended and is
framed by a per-run nonce read from stdin; nothing the code prints counts.

Returns:
{
    "status": "success" | "error",
    "data": <result> | <error message>
}

GET /ready
200 {"status": "ok"} once the egress policy is in place and this container's
latest self-test, a trivial Python eval run the way customer evals run, has
passed; 503 {"status": "error", "data": <why>} otherwise. /health checks only
the egress policy.
"""

import contextlib
import ctypes
import fcntl
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

import falcon
from egress_guard import EVAL_UID, allows_destination, policy_rules
from egress_guard import verify_egress as prepare_egress

EGRESS_GUARD = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "egress_guard.py"
)


# POST /execute answers only a caller that sends this deployment's API token as
# "Authorization: Bearer <token>". The token is read once, here, and removed from
# this process's environment, so no run (nsjail clears a jail's environment; the
# fallback passes FALLBACK_ENV only) and no process this server starts inherits it.
# Without a token of at least API_TOKEN_MIN_LENGTH characters every request is
# refused: /execute, /health and /ready answer 503 with API_TOKEN_UNSET_MESSAGE.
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
    fa-code-executor profile, which lifts it. An empty string when neither shows."""
    uid_map = _read_first_line(UID_MAP_PATH).split()
    if uid_map and uid_map != ["0", "0", "4294967295"]:
        return REMAP_CAUSE
    restricted = _read_first_line(USERNS_RESTRICT_PATH) == "1"
    if restricted and "fa-code-executor" not in _read_first_line(APPARMOR_LABEL_PATH):
        return RESTRICT_CAUSE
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


def _no_output_error(label: str, returncode: int, stderr: str) -> dict:
    if any(marker in stderr for marker in NSJAIL_LAUNCH_FAILURES):
        return {"status": "error", "data": _sandbox_unavailable()}
    return {"status": "error", "data": f"No output. {label}: {returncode}. {stderr}"}


DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 60
MB = 1024 * 1024
MAX_OUTPUT_BYTES = 1 * MB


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


def _egress_ports() -> list:
    return list(FALLBACK_EGRESS_PORTS)


# Which network failure an eval hit. DECISION: the runner classifies it (the smaller
# safe change: it has the eval's error text and can resolve the host itself), against
# egress_guard's own policy (policy_rules / allows_destination over DENIED_CIDRS plus
# CODE_EXECUTOR_INTERNAL_CIDRS, and FALLBACK_EGRESS_PORTS), never a copy of the ranges;
# the nft policy is unchanged. The answer gets a typed field, NETWORK_FAILURE_KEY, set
# here and nowhere else: _with_network_failure drops whatever the eval printed under
# that key. It is {"case": "private" | "port" | "resolve" | "unreachable",
# "host": cleaned host or None, "port": int or None}.
NETWORK_FAILURE_KEY = "network_failure"
_CODE_ERROR_PREFIXES = ("Runtime error: ", "Compilation error: ")
_RESOLVE_FAILURE = re.compile(
    r"Temporary failure in name resolution|Name or service not known"
    r"|Non-recoverable failure in name resolution"
    r"|\bgetaddrinfo (?:EAI_AGAIN|EAI_FAIL|EAI_NONAME|ENOTFOUND)\b"
)
_CONNECT_FAILURE = re.compile(
    r"Network is unreachable"
    r"|\[Errno \d+\] (?:Connection refused|No route to host|Connect call failed"
    r"|Operation not permitted|Permission denied)"
    r"|Tunnel connection failed: \d{3}|Unable to connect to proxy"
    r"|\bconnect (?:ENETUNREACH|ECONNREFUSED|EHOSTUNREACH|EACCES|EPERM)\b"
)
_HOST_PORT_PATTERNS = (
    # urllib3 / requests: HTTPConnectionPool(host='h', port=80)
    re.compile(r"host='(?P<host>[^']*)', port=(?P<port>\d+)"),
    # Node: connect ECONNREFUSED 10.0.0.1:80 ; getaddrinfo ENOTFOUND name
    re.compile(
        r"\b(?:connect|getaddrinfo) E[A-Z]+ (?P<host>[^\s:]+)(?::(?P<port>\d+))?(?=\s|$)"
    ),
    # A URL in the text.
    re.compile(r"https?://\[?(?P<host>[^\s/\]:'\"]+)\]?(?::(?P<port>\d+))?"),
)
_HOST_MAX_CHARS = 100
_HOST_DROPPED = re.compile(r"[^A-Za-z0-9.:_%\[\]-]")
_RESOLVE_WAIT_SECONDS = 2


def _clean_host(host: str | None) -> str | None:
    """A host from the eval's own text, safe to show: only host characters, capped."""
    cleaned = _HOST_DROPPED.sub("", host or "")[:_HOST_MAX_CHARS]
    return cleaned or None


def _resolve_addresses(host: str) -> list:
    """The addresses a name resolves to here, [] when it does not (in time)."""
    found: list = []

    def lookup():
        with contextlib.suppress(OSError, UnicodeError):
            found.extend(info[4][0] for info in socket.getaddrinfo(host, None))

    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(_RESOLVE_WAIT_SECONDS)
    return list(found)


def _internal_cidrs() -> tuple:
    raw = os.environ.get("CODE_EXECUTOR_INTERNAL_CIDRS", "")
    return tuple(part.strip() for part in raw.split(",")) if raw else ()


def _is_rejected_destination(host: str) -> bool:
    """True when the host, or an address it resolves to, is in the ranges the egress
    policy rejects (egress_guard.allows_destination)."""
    try:
        rules = policy_rules(FALLBACK_EGRESS_PORTS, _internal_cidrs())
    except Exception:  # noqa: BLE001 - invalid policy settings fail closed on destination probe
        return False
    if not rules["ports"]:
        return False
    bare = host.split("%", 1)[0].strip("[]")
    try:
        addresses = [str(ipaddress.ip_address(bare))]
    except ValueError:
        addresses = _resolve_addresses(bare)
    probe = rules["ports"][0]
    for address in addresses:
        try:
            if not allows_destination(rules, address, probe):
                return True
        except ValueError:
            continue
    return False


def _network_failure(data) -> dict | None:
    """The network failure an eval's error text shows, or None when it shows none."""
    if not isinstance(data, str) or not data.startswith(_CODE_ERROR_PREFIXES):
        return None
    text = data[:2000]
    resolve = bool(_RESOLVE_FAILURE.search(text))
    if not resolve and not _CONNECT_FAILURE.search(text):
        return None
    host = port = None
    for pattern in _HOST_PORT_PATTERNS:
        found = pattern.search(text)
        if found:
            host = _clean_host(found.group("host"))
            if found.group("port"):
                port = int(found.group("port"))
            break
    if resolve:
        case = "resolve"
    elif host and _is_rejected_destination(host):
        case = "private"
    elif port is not None and port not in FALLBACK_EGRESS_PORTS:
        case = "port"
    else:
        case = "unreachable"
    return {"case": case, "host": host, "port": port}


def _with_network_failure(result: dict) -> dict:
    """``result`` with NETWORK_FAILURE_KEY set by this server: the key an eval printed
    is always dropped, and only an error answer that shows a network failure gets one."""
    result.pop(NETWORK_FAILURE_KEY, None)
    if result.get("status") == "error":
        failure = _network_failure(result.get("data"))
        if failure is not None:
            result[NETWORK_FAILURE_KEY] = failure
    return result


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
    """Whether non-isolated nsjail runs may attach to the container network (-N).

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
_NSJAIL_SECCOMP_POLICY = (
    "POLICY eval_sandbox { "
    "ERRNO(1) { unshare, setns, clone { (clone_flags & 0x50000000) != 0 } }, "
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


def _jail_mounts(script_path: str, jail_script: str) -> list:
    """nsjail flags for one run's file system. The root is the container's, read only.
    The run gets its own empty /tmp and /dev/shm, a scripts directory that holds only
    its own script (bound read only), and an empty /proc: the kernel refuses a fresh
    procfs over the container's masked /proc, and the container's /proc, which the
    root bind would bring in, shows the server and the other runs, which share a uid."""
    return [
        "-R",
        "/",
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
        "-D",
        "/tmp",
        "-E",
        "TMPDIR=/tmp",
        "-E",
        "HOME=/tmp",
        "--seccomp_string",
        _NSJAIL_SECCOMP_POLICY,
    ]


def _execute_python_nsjail(code: str, input_data: dict, timeout: int) -> dict:
    """Execute Python code inside nsjail sandbox."""
    refusal = _prepare_network()
    if refusal is not None:
        return refusal
    script = _build_python_script(code, input_data)

    jail_script = f"{JAIL_SCRIPTS_DIR}/run.py"
    script_path = None

    try:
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
                str(FALLBACK_MAX_PROCESSES),
                "--time_limit",
                str(timeout),  # Wall clock limit
                *(
                    ["-N"] if _allow_network_setting() else []
                ),  # Share ONLY the network protected by prepare_egress.
            ],
            _network_command([PYTHON_PATH, "-I", jail_script]),
            script_path,
            jail_script,
        )

        return _run_jail(cmd, timeout, "Exit code")

    except subprocess.TimeoutExpired:
        return {"status": "error", "data": f"Execution timed out ({timeout}s)"}
    except Exception as e:
        return {"status": "error", "data": f"Sandbox error: {e}"}
    finally:
        if script_path is not None:
            with contextlib.suppress(OSError):
                os.remove(script_path)


NETWORKS = ("egress", "none")
SANDBOX_REQUIRED_MESSAGE = (
    "This run needs the code sandbox (nsjail), and it is not available on this host. "
    "See INSTALLATION.md, Code evals and the sandbox."
)


def _error(code: str, message: str) -> dict:
    return {"status": "error", "error_code": code, "data": message}


def _sandbox_required(message: str = SANDBOX_REQUIRED_MESSAGE) -> dict:
    return _error("SANDBOX_REQUIRED", message)


def _lowered(requested, server_limit: int) -> int:
    """A request may only lower a server limit. Anything that is not a positive whole number is
    ignored, so the server's own limit stands."""
    if isinstance(requested, bool) or not isinstance(requested, int) or requested <= 0:
        return server_limit
    return int(min(requested, server_limit))


class RunOptions:
    """What one request asks beyond the eval contract."""

    def __init__(self, network, require_sandbox, output_limit, memory_mb):
        self.network = network
        self.require_sandbox = require_sandbox
        self.output_limit = output_limit
        self.memory_mb = memory_mb

    @property
    def isolated(self) -> bool:
        # No network is a property of the jail, so it cannot be had without one.
        return bool(self.require_sandbox or self.network == "none")


def _run_options(data: dict) -> tuple:
    """(RunOptions, None), or (None, the error answer) for a value that is not allowed."""
    network = data.get("network")
    if network is None:
        network = "egress"
    if not isinstance(network, str) or network not in NETWORKS:
        return None, _error("INVALID_REQUEST", 'network must be "egress" or "none"')
    require_sandbox = data.get("require_sandbox")
    if require_sandbox is None:
        require_sandbox = False
    if not isinstance(require_sandbox, bool):
        return None, _error("INVALID_REQUEST", "require_sandbox must be true or false")
    return (
        RunOptions(
            network,
            require_sandbox,
            _lowered(data.get("max_output_bytes"), MAX_OUTPUT_BYTES),
            _lowered(data.get("memory_mb"), FALLBACK_PYTHON_AS_MB),
        ),
        None,
    )


def _whole_mb(size: int) -> int:
    return max(1, (size + MB - 1) // MB)


def _isolated_jail_flags(
    timeout: int, options: RunOptions, script_path: str, jail_script: str
) -> list:
    """nsjail flags for an isolated run. nsjail gives every jail its own pid, mount, ipc, uts,
    user and cgroup namespaces unless a --disable_clone_new* flag says otherwise, and none is set
    here. Without -N the jail also has its own, empty network namespace."""
    flags = [
        NSJAIL_PATH,
        "-Mo",
        "-Q",
        "--rlimit_as",
        str(options.memory_mb),
        "--rlimit_cpu",
        str(timeout),
        "--rlimit_fsize",
        str(_whole_mb(options.output_limit)),
        "--rlimit_nofile",
        "64",
        "--rlimit_nproc",
        str(FALLBACK_MAX_PROCESSES),
        "--time_limit",
        str(timeout),
    ]
    if options.network == "egress":
        flags.append("-N")  # Share ONLY the network protected by prepare_egress.
    flags += ["--user", str(EVAL_UID), "--group", str(EVAL_UID)]
    flags += _jail_mounts(script_path, jail_script)
    return flags + ["--"]


def _execute_python_isolated(
    code: str, input_data: dict, timeout: int, options: RunOptions
) -> dict:
    """Run customer Python in its own nsjail jail, never in the subprocess fallback."""
    if not NSJAIL_AVAILABLE:
        return _sandbox_required()
    if options.network == "egress":
        refusal = _prepare_network()
        if refusal is not None:
            return refusal
    script_path = None
    try:
        script_path = _write_run_script(_build_strict_script(code, input_data), ".py")
        jail_script = f"{JAIL_SCRIPTS_DIR}/run.py"
        # Every jail, whatever its network, execs through the inner filter
        # (egress_guard.restrict_child): no new user namespaces, no non-IP sockets.
        command = _network_command([PYTHON_PATH, "-I", jail_script])
        cmd = _isolated_jail_flags(timeout, options, script_path, jail_script) + command
        return _run_isolated_jail(cmd, timeout, options.output_limit)
    except subprocess.TimeoutExpired:
        return {"status": "error", "data": f"Timed out ({timeout}s)"}
    except OSError:
        # The script could not be written or nsjail could not be started: no sandbox.
        # No exception text: it can carry host paths.
        return _sandbox_required()
    finally:
        if script_path is not None:
            try:
                os.remove(script_path)
            except OSError:
                pass


def _run_isolated_jail(cmd: list, timeout: int, output_limit: int) -> dict:
    """Run the jail and read the one result line the runner's parent frames with this run's
    nonce. The nonce goes in on stdin: the runner's child, which runs the customer's code, has
    no stdin, and the script file does not hold it."""
    nonce = secrets.token_hex(16)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        subprocess.run(
            cmd,
            input=nonce.encode(),
            stdout=out,
            stderr=err,
            timeout=timeout + 5,
        )
        stdout = _read_capped(out, output_limit + 1)
        stderr = _read_capped(err, 4096)
        printed_bytes = os.fstat(out.fileno()).st_size
    if any(marker in stderr for marker in NSJAIL_LAUNCH_FAILURES):
        return _sandbox_required(_sandbox_unavailable())
    if printed_bytes >= output_limit:
        return {"status": "error", "data": "Output too large"}
    return _parse_strict_output(stdout, nonce)


def _parse_strict_output(stdout: str, nonce: str) -> dict:
    """The result of an isolated run: the one line that starts with this run's nonce. Any other
    line is something the code (or the jail) printed, and is ignored."""
    no_result = {"status": "error", "data": "The code ended without a result."}
    prefix = f"{nonce}:"
    lines = [line for line in stdout.splitlines() if line.startswith(prefix)]
    if len(lines) != 1:
        return no_result
    try:
        result = json.loads(lines[0][len(prefix) :])
    except ValueError:
        return no_result
    if not isinstance(result, dict):
        return no_result
    if result.get("status") == "success":
        data = result.get("data")
        if isinstance(data, dict) and isinstance(data.get("result"), str):
            return {"status": "success", "data": {"result": data["result"]}}
    elif result.get("status") == "error" and isinstance(result.get("data"), str):
        return {"status": "error", "data": result["data"]}
    return no_result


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
    return stream.read(limit).decode("utf-8", errors="replace")


def _run_jail(
    cmd: list, timeout: int, exit_label: str, *, cwd: str | None = None
) -> dict:
    """Run one nsjail command and return the run's parsed JSON result.

    Drains stdout and stderr under the combined MAX_OUTPUT_BYTES budget and
    rejects outputs that hit or exceed MAX_OUTPUT_BYTES (--rlimit_fsize cutoff).
    """
    stdout, stderr, returncode, overflowed = _run_nsjail_bounded(
        cmd, timeout=timeout + 5, cwd=cwd
    )
    if overflowed or len(stdout.encode("utf-8")) >= MAX_OUTPUT_BYTES:
        return {"status": "error", "data": "Output too large"}
    stdout = stdout.strip()
    if not stdout:
        return _no_output_error(exit_label, returncode, stderr.strip()[:500])
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        return {"status": "error", "data": f"Invalid JSON: {stdout[:200]}"}


def _run_contained(
    argv: list, script: str, suffix: str, timeout: int, address_space_mb: int
) -> dict:
    """Run one eval without nsjail and return its parsed JSON result.

    The script, the run's cwd, HOME and TMPDIR live in a private temp dir that
    is removed afterwards. Output goes to unlinked temp files, so RLIMIT_FSIZE
    caps it, the server never buffers more than MAX_OUTPUT_BYTES, and the run
    cannot swap them for something else.
    """
    if not FALLBACK_ALLOWED:
        return _sandbox_required(FALLBACK_REFUSED_MESSAGE)
    refusal = _prepare_network()
    if refusal is not None:
        return refusal
    run_dir = tempfile.mkdtemp(prefix="eval-")
    try:
        script_path = os.path.join(run_dir, f"eval{suffix}")
        with open(script_path, "w") as f:
            f.write(script)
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
            printed_bytes = os.fstat(out.fileno()).st_size

        if not stdout:
            return {
                "status": "error",
                "data": f"No output. Exit: {proc.returncode}. {stderr}",
            }
        # As in the jails, output whose size in bytes on disk reaches the limit
        # was cut off or is over it.
        if printed_bytes >= MAX_OUTPUT_BYTES:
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

    refusal = _prepare_network()
    if refusal is not None:
        return refusal
    jail_script = f"{JAIL_SCRIPTS_DIR}/run.js"
    script_path = None

    try:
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
                *(
                    ["-N"] if _allow_network_setting() else []
                ),  # Share ONLY the network protected by prepare_egress.
            ],
            _network_command([NODE_PATH, "--max-old-space-size=64", jail_script]),
            script_path,
            jail_script,
        )

        return _run_jail(cmd, timeout, "Exit", cwd="/tmp")

    except subprocess.TimeoutExpired:
        return {"status": "error", "data": f"Timed out ({timeout}s)"}
    except Exception as e:
        return {"status": "error", "data": f"Error: {e}"}
    finally:
        if script_path is not None:
            with contextlib.suppress(OSError):
                os.remove(script_path)


def _build_python_script(code: str, input_data: dict) -> str:
    """Build self-contained Python eval script."""
    input_json = json.dumps(input_data, default=str)
    return f"""
import json, sys, inspect, numbers

def plain_number(value):
    # The scorer reads Python's own bool, int and float. Other numbers (numpy's,
    # Decimal, Fraction) become a plain float, and numpy's bool a plain bool.
    if isinstance(value, (bool, int, float)):
        return value
    numpy = sys.modules.get("numpy")
    if numpy is not None and isinstance(value, numpy.bool_):
        return bool(value)
    decimal = sys.modules.get("decimal")
    if isinstance(value, numbers.Real) or (decimal is not None and isinstance(value, decimal.Decimal)):
        return float(value)
    return value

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

    name = "evaluate" if exec_globals.get("evaluate") else "main"
    fn = exec_globals.get(name)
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

        result = plain_number(fn(**call_args))

        if inspect.iscoroutine(result) or inspect.isasyncgen(result):
            # An async generator has no sync close, and one never started needs none.
            if inspect.iscoroutine(result):
                result.close()
            print(json.dumps({{"status": "error", "data": f"Code evals call {{name}}() without awaiting it. Define {{name}}() with def, not async def."}}))
        elif isinstance(result, dict):
            for key in ("result", "score"):
                if key in result:
                    result[key] = plain_number(result[key])
            if "score" in result:
                result["result"] = result.pop("score")
            print(json.dumps({{"status": "success", "data": result}}, default=str))
        elif isinstance(result, (bool, int, float)):
            # As it is: the scorer clamps a number and words the reason.
            print(json.dumps({{"status": "success", "data": result}}))
        elif result is None:
            print(json.dumps({{"status": "skip", "data": None}}))
        else:
            print(json.dumps({{"status": "success", "data": {{"result": float(bool(result)), "reason": str(result)[:200]}}}}))
    except Exception as e:
        print(json.dumps({{"status": "error", "data": f"Runtime error: {{e}}"}}))

if __name__ == "__main__":
    main()
"""


def _build_strict_script(code: str, input_data: dict) -> str:
    """The runner of an isolated run. It holds no per-run secret.

    The parent forks the child first. The child drops stdin, stdout and stderr, runs the
    customer's code, calls main(**inputs) and sends one JSON result to the parent over a pipe.
    Only after the child has ended does the parent read the nonce from its stdin and print the
    result as one nonce-framed line. Customer code cannot write that line: it never sees the
    nonce, its output goes nowhere, and a run that ends any other way (os._exit, a signal,
    sys.exit) has no result and reads as an error. What runs the code and shapes the cell text
    is local to the child's function scopes, not to the namespace the customer's code defines
    names in, so no definition of theirs can replace it.
    """
    input_json = json.dumps(input_data, default=str)
    return f"""
import json, os, sys

NO_RESULT = "The code ended without a result."
PIPE_LIMIT = 4 * 1024 * 1024


def run_code(input_json, user_code):
    import inspect, typing, math, re, collections, datetime, itertools, functools
    dumps = json.dumps
    input_data = json.loads(input_json)
    namespace = {{
        "__builtins__": __builtins__,
        **vars(typing),
        "math": math,
        "re": re,
        "collections": collections,
        "datetime": datetime,
        "itertools": itertools,
        "functools": functools,
    }}
    try:
        exec(user_code, namespace)
    except BaseException as e:
        return {{"status": "error", "data": f"Compilation error: {{e}}"}}
    fn = namespace.get("main")
    if not callable(fn):
        return {{"status": "error", "data": "Code must define a callable 'main' function."}}
    try:
        value = fn(**input_data)
        if inspect.iscoroutine(value):
            value.close()
            return {{"status": "error", "data": "main() must be defined with def, not async def."}}
        text = dumps(value, default=str) if isinstance(value, (dict, list)) else str(value)
        return {{"status": "success", "data": {{"result": text}}}}
    except Exception as e:
        return {{"status": "error", "data": f"Runtime error: {{e}}"}}
    except BaseException as e:
        return {{"status": "error", "data": f"Runtime error: {{type(e).__name__}}"}}


def child(write_fd):
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    os.close(devnull)
    try:
        payload = json.dumps(run_code({input_json!r}, {code!r})).encode()
        while payload:
            payload = payload[os.write(write_fd, payload):]
    finally:
        os._exit(0)


def parent(read_fd):
    try:
        import ctypes
        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE 0: no ptrace, no /proc/pid/mem
    except Exception:
        pass
    chunks, size = [], 0
    while size <= PIPE_LIMIT:
        chunk = os.read(read_fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks), size > PIPE_LIMIT


def main():
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        child(write_fd)
    os.close(write_fd)
    payload, too_large = parent(read_fd)
    try:
        os.waitpid(pid, 0)
    except OSError:
        pass
    result = {{"status": "error", "data": NO_RESULT}}
    if too_large:
        result = {{"status": "error", "data": "Output too large"}}
    elif payload:
        try:
            answer = json.loads(payload)
            if answer.get("status") in ("success", "error"):
                result = answer
        except Exception:
            pass
    nonce = sys.stdin.readline().strip()
    sys.stdout.write("\\n" + nonce + ":" + json.dumps(result) + "\\n")
    sys.stdout.flush()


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


# GET /ready reads the result of a self-test: SELF_TEST_CODE run the way a Python
# eval runs, by a background thread, every SELF_TEST_INTERVAL seconds. The gunicorn
# workers share one self-test per interval through two files in the container's
# /tmp (a tmpfs in Compose, an emptyDir in Helm). A flock picks the worker that
# runs it; the kernel releases it if that worker dies mid-run, where an O_EXCL
# lock file would stay behind. Times are time.monotonic(), CLOCK_MONOTONIC on
# Linux: one clock for every process on the host, so the workers can compare them.
SELF_TEST_CODE = "def evaluate():\n    return True\n"
SELF_TEST_INTERVAL = 10  # seconds, about a readiness probe's period
SELF_TEST_DIR = "/tmp"
SELF_TEST_LOCK = "fa-executor-self-test.lock"
SELF_TEST_STATE = "fa-executor-self-test.json"
SELF_TEST_PENDING = "The code sandbox's self-test has not finished yet."
INIT_STAT_PATH = "/proc/1/stat"


def _container() -> str:
    """When this container's PID 1 started, in clock ticks since the host booted
    (field 22 of its stat; execve keeps it, and it never repeats within a boot). A
    restarted container can keep the old one's /tmp (a Kubernetes emptyDir does),
    and the old one's result must not count. Containers that share their pod's
    process namespace keep PID 1 across restarts, so there it cannot tell them apart."""
    try:
        with open(INIT_STAT_PATH, encoding="utf-8", errors="replace") as handle:
            return handle.read().rsplit(")", 1)[1].split()[19]
    except OSError:
        return ""


def _read_self_test() -> dict | None:
    path = os.path.join(SELF_TEST_DIR, SELF_TEST_STATE)
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(state, dict) or state.get("container") != _container():
        return None
    return state


def _write_self_test(state: dict) -> None:
    """Replace the shared result in one step, so a reader never sees half of it."""
    fd, path = tempfile.mkstemp(prefix=".fa-executor-self-test-", dir=SELF_TEST_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({**state, "container": _container()}, handle)
        os.replace(path, os.path.join(SELF_TEST_DIR, SELF_TEST_STATE))
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)


def _self_test() -> str | None:
    """None when SELF_TEST_CODE runs, otherwise the run's own sentence. Its limit is
    the customer run's default: a shorter one would end a slow run as a failure,
    which reads not ready at once, before that patience."""
    run = _execute_python_nsjail if NSJAIL_AVAILABLE else _execute_python_fallback
    result = run(SELF_TEST_CODE, {}, DEFAULT_TIMEOUT)
    if result.get("status") == "success":
        return None
    return str(result.get("data"))


def _run_self_test_when_due() -> float:
    """Run the self-test unless another worker is running it or the last one
    finished less than SELF_TEST_INTERVAL ago; return the seconds to wait."""
    lock = os.open(
        os.path.join(SELF_TEST_DIR, SELF_TEST_LOCK),
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
    )
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return SELF_TEST_INTERVAL
        state = _read_self_test() or {}
        finished_at = state.get("finished_at")
        if finished_at is not None and state.get("running_since") is None:
            wait = finished_at + SELF_TEST_INTERVAL - time.monotonic()
            if wait > 0:
                return float(wait)
        _write_self_test({**state, "running_since": time.monotonic()})
        failure = _self_test()
        _write_self_test({"failure": failure, "finished_at": time.monotonic()})
        return SELF_TEST_INTERVAL
    finally:
        os.close(lock)


def _self_test_loop() -> None:
    while True:
        try:
            wait = _run_self_test_when_due()
        except Exception:
            # Logged, then tried again. /ready reads not ready once the result is
            # overdue, so a loop that keeps failing fails closed.
            logging.getLogger(__name__).exception("SELF_TEST_FAILED")
            wait = SELF_TEST_INTERVAL
        time.sleep(wait)


def _not_ready_reason(state: dict | None, now: float) -> str | None:
    """Why /ready answers 503, or None for 200. A failed self-test counts at once.
    Otherwise the last result stands until the next one is DEFAULT_TIMEOUT overdue,
    counted from the running self-test's start or, when none runs, from when it was
    due: a slow host reads not ready only after the patience a customer run gets."""
    if state is None or state.get("finished_at") is None:
        return SELF_TEST_PENDING
    failure = state.get("failure")
    if failure is not None:
        return str(failure)
    awaited_since = state.get("running_since")
    if awaited_since is None:
        awaited_since = state["finished_at"] + SELF_TEST_INTERVAL
    if now - awaited_since > DEFAULT_TIMEOUT:
        return SELF_TEST_PENDING
    return None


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

        options, refusal = _run_options(data)
        if refusal is not None:
            resp.media = refusal
            return
        if options.isolated and language != "python":
            resp.media = _error(
                "INVALID_REQUEST",
                "Isolated runs (network none or require_sandbox) are Python only",
            )
            return

        if options.isolated and not isinstance(input_data, dict):
            resp.media = _error("INVALID_REQUEST", "input_data must be an object")
            return

        start = time.time()

        if options.isolated:
            result = _execute_python_isolated(code, input_data, timeout, options)
        elif language == "javascript":
            result = _execute_javascript(code, input_data, timeout)
        elif NSJAIL_AVAILABLE:
            result = _execute_python_nsjail(code, input_data, timeout)
        else:
            result = _execute_python_fallback(code, input_data, timeout)
        if not isinstance(result, dict):
            # The run's stdout parsed as JSON, but not as a result object.
            result = {"status": "error", "data": "Invalid result"}

        result = _with_network_failure(result)
        elapsed = time.time() - start
        result["execution_time"] = round(elapsed, 3)

        resp.media = result


class HealthResource:
    def on_get(self, req, resp):
        refusal = _prepare_network()
        if refusal is not None:
            resp.status = falcon.HTTP_503
            resp.media = refusal
            return
        resp.media = {
            "status": "ok",
            "nsjail": NSJAIL_AVAILABLE,
            "python": PYTHON_PATH,
            "node": NODE_PATH,
            # Configured policy; execution refuses if it cannot be installed.
            "egress_ports": _egress_ports(),
            "network_isolated": NSJAIL_AVAILABLE and not _allow_network_setting(),
            "token_configured": bool(API_TOKEN),
        }


class ReadyResource:
    """Each worker starts the self-test loop on its first /readyz, so an executor
    that nothing probes this way runs no self-tests."""

    def __init__(self):
        self._self_tests = None

    def on_get(self, req, resp):
        # A server without a token runs nothing, its own self-test included.
        if not API_TOKEN:
            resp.status = "503 Service Unavailable"
            resp.media = {
                "status": TOKEN_UNCONFIGURED,
                "token_configured": False,
            }
            return
        if self._self_tests is None:
            self._self_tests = threading.Thread(
                target=_self_test_loop, name="self-test", daemon=True
            )
            self._self_tests.start()
        refusal = _prepare_network()
        if refusal is not None:
            resp.status = falcon.HTTP_503
            resp.media = refusal
            return
        reason = _not_ready_reason(_read_self_test(), time.monotonic())
        if reason is not None:
            resp.status = falcon.HTTP_503
            resp.media = {"status": "error", "data": reason}
            return
        resp.media = {"status": "ok", "token_configured": True}


app = falcon.App()
app.add_route("/execute", ExecuteResource())
app.add_route("/health", HealthResource())
app.add_route("/healthz", HealthResource())
app.add_route("/readyz", ReadyResource())

if _api_token_unset():
    # gunicorn's error log, so the line sits next to gunicorn's own in
    # `docker compose logs code-executor`.
    logging.getLogger("gunicorn.error").error(API_TOKEN_UNSET_LOG)
