"""
Code Executor HTTP API Server.

Provides a simple HTTP endpoint for executing untrusted code in nsjail sandboxes.
Each nsjail run sees its own script directory only, at /sandbox, never the
scripts of other runs in the same container. Falls back to subprocess isolation when nsjail is not available: each run is a
child in its own session and private temp dir, with an empty environment and
CPU, address-space, process, file-size and open-file limits; the session is
killed when the run ends or times out. Where the kernel has Landlock network
rules (Linux 6.7+), a fallback run may open TCP connections only to
CODE_EXECUTOR_EGRESS_PORTS (80 and 443) when CODE_EXECUTOR_ALLOW_NETWORK is
on, to no port when it is off, and listen on none; elsewhere it reaches every
port the server can. The fallback does not isolate the
filesystem beyond what the server's own (unprivileged) user can reach.
Concurrent runs share that user, and a process that starts a session of its
own outlives its run (RLIMIT_NPROC caps how many can).

Network access (CODE_EXECUTOR_ALLOW_NETWORK, off by default): off, an nsjail
run gets a new, empty network namespace and every run's in-process guard
raises on any network call. On, the server loads the nftables table
inet codeexec at start and does not start without it; the table lets the
run's uid reach public IPv4 addresses on the egress ports and DNS on one
resolver only. The in-process guard then resolves before it connects and
raises on any address that is not public.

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
import ipaddress
import json
import os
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

# Outbound network access is disabled by default so untrusted code evals cannot
# reach cloud metadata (169.254.169.254), loopback, or internal services. On,
# runs reach public IPv4 addresses only: the nftables table (see
# _nftables_ruleset) in the kernel and the in-process guard of each run.
CODE_EXECUTOR_ALLOW_NETWORK = os.environ.get(
    "CODE_EXECUTOR_ALLOW_NETWORK", ""
).strip().lower() in ("1", "true", "yes")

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

# ── Network table (nftables), loaded only with CODE_EXECUTOR_ALLOW_NETWORK ──

# The IPv4 part of the blocked set: every IPv4 address that
# tfc.utils.ssrf_guard.classify_ip does not call public, and all of
# 192.0.0.0/24. The CIDRs do not overlap, as an nftables interval set needs:
# 100.100.100.200 (Alibaba's metadata service) lies in 100.64.0.0/10 and
# 255.255.255.255 in 240.0.0.0/4.
BLOCKED_IPV4_NETWORKS = (
    "0.0.0.0/8",  # this network
    "10.0.0.0/8",
    "100.64.0.0/10",  # carrier-grade NAT
    "127.0.0.0/8",  # loopback
    "168.63.129.16/32",  # Azure's WireServer
    "169.254.0.0/16",  # link-local, with the cloud metadata services
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/4",  # multicast
    "240.0.0.0/4",  # reserved, with broadcast
)
NFT_TABLE = "codeexec"
# Debian's nftables package installs /usr/sbin/nft, which Standalone's PATH
# leaves out.
NFT_PATH = shutil.which("nft") or "/usr/sbin/nft"
RESOLV_CONF = "/etc/resolv.conf"


def _dns_server_ip() -> str:
    """The one resolver runs may query: CODE_EXECUTOR_DNS_IP, else the first
    nameserver in /etc/resolv.conf (the cluster DNS in a pod); "" if neither."""
    configured = os.environ.get("CODE_EXECUTOR_DNS_IP", "").strip()
    if configured:
        return configured
    try:
        with open(RESOLV_CONF) as f:
            for line in f:
                fields = line.split()
                if len(fields) >= 2 and fields[0] == "nameserver":
                    return fields[1]
    except OSError:
        pass
    return ""


def _dns_ipv4() -> str:
    """The resolver's address, which must be an IPv4 address (the table drops
    IPv6). A loopback one, such as Docker's embedded DNS at 127.0.0.11, is
    allowed: runs reach it on port 53 and no other loopback address."""
    value = _dns_server_ip()
    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError:
        raise ValueError(
            "CODE_EXECUTOR_DNS_IP (else the first nameserver in "
            f"{RESOLV_CONF}) must be an IPv4 address: {value!r}"
        ) from None


def _blocked_cidrs_setting() -> tuple[str, ...]:
    """CODE_EXECUTOR_BLOCKED_CIDRS: the cluster's pod and service CIDRs,
    comma-separated, blocked on top of BLOCKED_IPV4_NETWORKS. IPv6 CIDRs are
    accepted and add nothing: IPv6 is blocked entirely."""
    value = os.environ.get("CODE_EXECUTOR_BLOCKED_CIDRS", "")
    networks = []
    for raw in value.split(","):
        item = raw.strip()
        if not item:
            continue
        try:
            networks.append(str(ipaddress.ip_network(item, strict=False)))
        except ValueError:
            raise ValueError(
                "CODE_EXECUTOR_BLOCKED_CIDRS must list CIDRs, comma-separated: "
                f"{value!r}"
            ) from None
    return tuple(networks)


def _network_guard_uid() -> int:
    """The uid whose traffic the table filters: the jail's (-u) under nsjail;
    in the fallback, the server's own, which its runs inherit."""
    return NSJAIL_RUN_UID if NSJAIL_AVAILABLE else os.geteuid()


def _nftables_ruleset(
    uid: int,
    dns_ip: str,
    extra_cidrs: tuple[str, ...] | list[str],
    ports: tuple[int, ...] | list[int],
) -> str:
    """The nftables table inet codeexec, as `nft -f -` reads it.

    Sockets of `uid` may send DNS (UDP and TCP port 53, matched on the
    connection's original destination) to `dns_ip`, also when it is a
    loopback address, and open TCP connections on `ports` to
    IPv4 addresses outside the blocked set (BLOCKED_IPV4_NETWORKS and
    `extra_cidrs`). They reach no other loopback destination (127.0.0.1:8060
    included) and no IPv6 address, and everything else they send is dropped.
    Other uids (the server itself) are not filtered. The first two lines make
    loading it again replace the table instead of adding a second copy of
    each rule.
    """
    dns = ipaddress.IPv4Address(dns_ip)
    port_numbers = [int(port) for port in ports]
    if not port_numbers or not all(0 < port < 65536 for port in port_numbers):
        raise ValueError(f"the egress ports must be TCP ports: {ports!r}")
    networks = [
        network
        for network in (
            ipaddress.ip_network(cidr, strict=False)
            for cidr in (*BLOCKED_IPV4_NETWORKS, *extra_cidrs)
        )
        if isinstance(network, ipaddress.IPv4Network)
    ]
    # A network inside another one is left out: interval set elements must
    # not overlap.
    disjoint = sorted(
        {
            network
            for network in networks
            if not any(
                network != other and network.subnet_of(other) for other in networks
            )
        },
        key=lambda network: int(network.network_address),
    )
    elements = ", ".join(
        str(network.network_address) if network.prefixlen == 32 else str(network)
        for network in disjoint
    )
    port_list = ", ".join(str(port) for port in port_numbers)
    lines = [
        f"table inet {NFT_TABLE}",
        f"delete table inet {NFT_TABLE}",
        f"table inet {NFT_TABLE} {{",
        "    set blocked4 {",
        "        type ipv4_addr",
        "        flags interval",
        "        auto-merge",
        f"        elements = {{ {elements} }}",
        "    }",
        "    chain out {",
        "        type filter hook output priority 0; policy accept;",
        f"        meta skuid != {int(uid)} accept",
        # The connection's original destination: Docker's embedded DNS
        # (127.0.0.11) rewrites port 53 to another port before this hook.
        f"        meta l4proto udp ct original ip daddr {dns} "
        "ct original proto-dst 53 accept",
        f"        meta l4proto tcp ct original ip daddr {dns} "
        "ct original proto-dst 53 accept",
        '        oifname "lo" drop',
        "        meta nfproto ipv6 drop",
        "        ip daddr @blocked4 drop",
        f"        tcp dport {{ {port_list} }} accept",
        "        drop",
        "    }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def _apply_nftables(ruleset: str) -> None:
    """Load `ruleset` with `nft -f -`, one atomic transaction."""
    try:
        result = subprocess.run(
            [NFT_PATH, "-f", "-"],
            input=ruleset,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"cannot run {NFT_PATH}: {e}") from None
    if result.returncode != 0:
        raise RuntimeError(
            f"nft -f - exited with {result.returncode}: {result.stderr.strip()[:500]}"
        )


def _nftables_table_loaded() -> bool:
    """Whether the table inet codeexec is loaded (`nft list table`)."""
    try:
        result = subprocess.run(
            [NFT_PATH, "list", "table", "inet", NFT_TABLE],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _install_network_table() -> None:
    """With CODE_EXECUTOR_ALLOW_NETWORK on, load the table before the server
    takes a request, or stop the server: runs never get the network without
    it. Off, nothing is loaded and nft is never run.

    Network on needs nsjail: the table matches the jail's own uid, and the
    subprocess fallback runs code under the server's uid, so it has no uid of
    its own to match (and the server's replies would be filtered too)."""
    if not CODE_EXECUTOR_ALLOW_NETWORK:
        return
    if not NSJAIL_AVAILABLE:
        raise RuntimeError(
            "code-executor: CODE_EXECUTOR_ALLOW_NETWORK is on, but nsjail is not "
            "available. Network access for code runs needs nsjail; turn "
            "CODE_EXECUTOR_ALLOW_NETWORK off to run without it."
        )
    try:
        _apply_nftables(
            _nftables_ruleset(
                _network_guard_uid(),
                _dns_ipv4(),
                _blocked_cidrs_setting(),
                FALLBACK_EGRESS_PORTS,
            )
        )
        if not _nftables_table_loaded():
            raise RuntimeError(f"nft list table inet {NFT_TABLE} does not find it")
    except (RuntimeError, ValueError) as e:
        raise RuntimeError(
            "code-executor: CODE_EXECUTOR_ALLOW_NETWORK is on, but the nftables "
            f"table inet {NFT_TABLE} could not be loaded ({e}). The server does "
            "not start without it: run it as root with CAP_NET_ADMIN and the "
            "nft command, or turn CODE_EXECUTOR_ALLOW_NETWORK off."
        ) from e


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
    for port in (p for p in sys.argv[7].split(",") if p.strip()):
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


def _cgroupv2_pids_flags() -> list[str]:
    """Return per-jail cgroup v2 pids limit flags when cgroup v2 is writable."""
    controllers = os.path.join(CGROUPV2_MOUNT, "cgroup.controllers")
    if not (os.path.isfile(controllers) and os.access(CGROUPV2_MOUNT, os.W_OK)):
        return []
    try:
        with open(controllers) as f:
            if "pids" not in f.read().split():
                return []
    except OSError:
        return []
    return [
        "--use_cgroupv2",
        "--cgroupv2_mount",
        CGROUPV2_MOUNT,
        "--cgroup_pids_max",
        str(FALLBACK_MAX_PROCESSES),
    ]


def _nsjail_command(run_dir: str, limits: list, argv: list) -> list:
    """nsjail's command line for one run: `limits` are its rlimit and time
    flags, `argv` the interpreter command run inside the jail."""
    return [
        NSJAIL_PATH,
        "-Mo",  # Standalone once mode
        "-Q",  # Really quiet (only fatal logs)
        # With network on, the jail's uid is the same number outside its user
        # namespace (inside:outside:count), so the nftables table, which
        # matches the socket owner's uid as the host sees it, applies to
        # every socket the run opens. The run directory is already owned by
        # that uid (_write_script).
        "-u",
        (
            f"{NSJAIL_RUN_UID}:{NSJAIL_RUN_UID}:1"
            if CODE_EXECUTOR_ALLOW_NETWORK
            else str(NSJAIL_RUN_UID)
        ),
        "-g",
        (
            f"{NSJAIL_RUN_GID}:{NSJAIL_RUN_GID}:1"
            if CODE_EXECUTOR_ALLOW_NETWORK
            else str(NSJAIL_RUN_GID)
        ),
        *_cgroupv2_pids_flags(),
        *limits,
        # Network off: the run gets a new, empty network namespace. On (-N):
        # it shares the pod's, which is safe only with the nftables table
        # inet codeexec loaded. The server does not start without it
        # (_install_network_table), and the table lets the jail's uid reach
        # public IPv4 addresses on the egress ports and DNS on one resolver,
        # never loopback (this server's own 127.0.0.1:8060) or IPv6.
        *(["-N"] if CODE_EXECUTOR_ALLOW_NETWORK else []),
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

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout + 5,  # nsjail has its own timeout
            )

        stdout = result.stdout.strip()
        if not stdout:
            stderr = result.stderr.strip()[:500]
            return {
                "status": "error",
                "data": f"No output. Exit code: {result.returncode}. {stderr}",
            }

        if len(stdout) > MAX_OUTPUT_BYTES:
            return {
                "status": "error",
                "data": f"Output too large ({len(stdout)} bytes)",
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
                    (
                        ",".join(str(port) for port in FALLBACK_EGRESS_PORTS)
                        if CODE_EXECUTOR_ALLOW_NETWORK
                        else ""
                    )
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

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout + 5,
                cwd="/tmp",
            )

        stdout = result.stdout.strip()
        if not stdout:
            stderr = result.stderr.strip()[:500]
            return {
                "status": "error",
                "data": f"No output. Exit: {result.returncode}. {stderr}",
            }

        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return {"status": "error", "data": f"Invalid JSON: {stdout[:200]}"}

    except subprocess.TimeoutExpired:
        return {"status": "error", "data": f"Timed out ({timeout}s)"}
    except Exception as e:
        return {"status": "error", "data": f"Error: {e}"}


# The network rules of a Python run, defined at the top of its script and
# installed before the user code runs (see _python_network_guard).
#
# Off (allow_public_egress False): every network call raises PermissionError.
# On: a run connects over IPv4 to public addresses only.
#   - socket.getaddrinfo resolves once and raises when any address in the
#     answer is not public; it returns the answer's IPv4 entries only.
#   - An audit hook checks the address each socket.connect goes to, which must
#     be a literal public IPv4 address, so a second lookup that answers with
#     another address still fails at connect. A name there (resolved by C code
#     the hook does not see) and every IPv6 or Unix socket address fail.
#   - Datagrams (sendto, sendmsg, a UDP connect) go to dns_ip, port 53, only.
#     A connect, UDP or TCP, to dns_ip port 53 is allowed also when dns_ip is
#     a loopback address (Docker's embedded DNS, 127.0.0.11).
#   - No socket may bind.
# The classifier is a standard-library copy of tfc.utils.ssrf_guard.classify_ip
# and its tables, since the executor image ships neither the backend nor its
# packages. `blocked` adds the server's blocked IPv4 CIDRs. install=False only
# returns the helpers (the tests use it).
_PYTHON_NETWORK_GUARD = '''
def _network_guard(allow_public_egress=False, dns_ip=None, blocked=(), install=True):
    import errno as _errno
    import ipaddress as _ipaddress
    import socket as _net
    import sys as _sys

    _NEVER_ALLOWED_NETWORKS = tuple(
        _ipaddress.ip_network(n)
        for n in (
            "0.0.0.0/8",
            "255.255.255.255/32",
            "100.100.100.200/32",
            "fd00:ec2::/32",
            "fd00:c1::a9fe:a9fe/128",
            "fd20:ce::254/128",
            "168.63.129.16/32",
        )
    )
    _NAT64_WELL_KNOWN = _ipaddress.ip_network("64:ff9b::/96")
    _NAT64_LOCAL_USE = _ipaddress.ip_network("64:ff9b:1::/48")
    _IPV6_ZERO_BLOCK = _ipaddress.ip_network("::/8")
    _CGNAT_NETWORK = _ipaddress.ip_network("100.64.0.0/10")
    _IPV6_SITE_LOCAL_NETWORK = _ipaddress.ip_network("fec0::/10")
    _BLOCKED_IPV4 = tuple(
        network
        for network in (_ipaddress.ip_network(n, strict=False) for n in blocked)
        if network.version == 4
    )
    _DENIED = "network destination not allowed"
    _DISABLED = "Outbound network access is disabled in code evaluation"

    def ip_class(address):
        # "public", "private" or "never", as classify_ip answers.
        ip = _ipaddress.ip_address(address)
        if ip.version == 6:
            if ip.teredo:
                return "never"
            if ip in _NAT64_LOCAL_USE:
                return "never"
            if (
                ip in _IPV6_ZERO_BLOCK
                and ip.ipv4_mapped is None
                and ip not in _NAT64_WELL_KNOWN
            ):
                return "never"
            if ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            elif ip.sixtofour:
                ip = ip.sixtofour
            elif ip in _NAT64_WELL_KNOWN:
                ip = _ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if (
            ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or any(ip in net for net in _NEVER_ALLOWED_NETWORKS)
        ):
            return "never"
        if (
            ip.is_private
            or ip.is_reserved
            or ip in _CGNAT_NETWORK
            or ip in _IPV6_SITE_LOCAL_NETWORK
        ):
            return "private"
        return "public"

    def public_ipv4(address):
        # Whether a run may connect to `address`: a literal dotted IPv4
        # address that is public and outside the blocked CIDRs.
        if not isinstance(address, str):
            return False
        try:
            ip = _ipaddress.IPv4Address(address)
        except ValueError:
            return False
        return ip_class(ip) == "public" and not any(ip in n for n in _BLOCKED_IPV4)

    def deny():
        raise PermissionError(_errno.EACCES, _DENIED)

    def check_answer(infos):
        # The answer's IPv4 entries, or PermissionError when any address in it
        # is not public. IPv6 entries are left out: no IPv6 is connected to.
        kept = []
        for info in infos:
            address = str(info[4][0]).split("%", 1)[0]
            if info[0] == _net.AF_INET:
                if not public_ipv4(address):
                    deny()
                kept.append(info)
                continue
            try:
                public = ip_class(address) == "public"
            except ValueError:
                public = False
            if not public:
                deny()
        if not kept:
            deny()
        return kept

    def wrap_getaddrinfo(lookup):
        def getaddrinfo(*args, **kwargs):
            return check_answer(lookup(*args, **kwargs))

        return getaddrinfo

    def is_dns(address):
        return (
            dns_ip is not None
            and isinstance(address, tuple)
            and len(address) == 2
            and address[0] == dns_ip
            and address[1] == 53
        )

    _NET_EVENTS = frozenset(
        {
            "socket.connect",
            "socket.bind",
            "socket.sendto",
            "socket.sendmsg",
            "socket.getaddrinfo",
            "http.client.connect",
            "urllib.Request",
        }
    )

    def audit_hook(event, args):
        if event not in _NET_EVENTS:
            return
        if not allow_public_egress:
            raise PermissionError(_DISABLED)
        if event == "socket.connect":
            sock, address = args[0], args[1]
            if getattr(sock, "family", None) != _net.AF_INET:
                deny()
            if is_dns(address):
                return  # the resolver, port 53, also when it is loopback
            if getattr(sock, "type", None) == _net.SOCK_DGRAM:
                deny()
            if not (
                isinstance(address, tuple)
                and len(address) == 2
                and public_ipv4(address[0])
            ):
                deny()
        elif event in ("socket.sendto", "socket.sendmsg"):
            address = args[-1]
            if event == "socket.sendmsg" and address is None:
                return  # a connected socket, whose connect was checked
            if not is_dns(address):
                deny()
        elif event == "socket.bind":
            raise PermissionError(
                _errno.EACCES, "binding a socket is not allowed in code evaluation"
            )

    if install:
        if allow_public_egress:
            _net.getaddrinfo = wrap_getaddrinfo(_net.getaddrinfo)
        _sys.addaudithook(audit_hook)
    return {
        "ip_class": ip_class,
        "public_ipv4": public_ipv4,
        "check_answer": check_answer,
        "wrap_getaddrinfo": wrap_getaddrinfo,
        "audit_hook": audit_hook,
    }
'''


def _network_guard_config() -> dict:
    """What the in-process guard of a run needs: whether public egress is on,
    the resolver it may send DNS datagrams to, and the blocked IPv4 CIDRs."""
    if not CODE_EXECUTOR_ALLOW_NETWORK:
        return {"allow_public_egress": False, "dns_ip": None, "blocked": []}
    try:
        dns_ip: str | None = _dns_ipv4()
    except ValueError:
        dns_ip = None
    return {
        "allow_public_egress": True,
        "dns_ip": dns_ip,
        "blocked": [*BLOCKED_IPV4_NETWORKS, *_blocked_cidrs_setting()],
    }


def _python_network_guard() -> str:
    """The lines at the top of a Python run's script that install its network
    rules (_PYTHON_NETWORK_GUARD)."""
    config = _network_guard_config()
    return (
        f"{_PYTHON_NETWORK_GUARD}\n"
        f"_network_guard(allow_public_egress={config['allow_public_egress']!r}, "
        f"dns_ip={config['dns_ip']!r}, blocked={config['blocked']!r})\n"
    )


def _build_python_script(code: str, input_data: dict) -> str:
    """Build self-contained Python eval script."""
    input_json = json.dumps(input_data, default=str)
    return f"""
import json, sys, inspect
{_python_network_guard()}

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


# The network rules of a JavaScript run, the same as a Python run's
# (_PYTHON_NETWORK_GUARD), placed after 'use strict' at the top of its script,
# in a function of their own so their names stay out of the user code's way.
# Off: connecting, listening, sending datagrams and dns.lookup throw. On:
#   - dns.lookup (and a `lookup` given to a connect call) answers only when
#     every address is public, with the IPv4 entries alone;
#   - net.Socket.prototype.connect, net.connect and net.createConnection go
#     only to a public IPv4 address or a name (looked up as above), never to a
#     pipe, loopback, a blocked address or IPv6; tls, http and fetch connect
#     through them;
#   - datagrams go to the resolver, port 53, only; no server may listen.
# __CODEEXEC_CONFIG__ becomes _network_guard_config() as JSON.
_JS_NETWORK_GUARD = """(function (config) {
    const dgram = require('dgram');
    const dns = require('dns');
    const net = require('net');
    const DISABLED = 'Outbound network access is disabled in code evaluation';
    const DENIED = 'network destination not allowed';
    const NO_LISTEN = 'listening for connections is not allowed in code evaluation';
    const GUARDED = Symbol('codeexec.guarded');

    function failure(message) {
        const error = new Error(message);
        error.code = 'EACCES';
        return error;
    }

    if (!config.allow_public_egress) {
        const disabled = function () {
            throw failure(DISABLED);
        };
        net.connect = disabled;
        net.createConnection = disabled;
        net.Socket.prototype.connect = disabled;
        net.Server.prototype.listen = disabled;
        dgram.Socket.prototype.bind = disabled;
        dgram.Socket.prototype.connect = disabled;
        dgram.Socket.prototype.send = disabled;
        dns.lookup = disabled;
        return;
    }

    function ipv4Value(address) {
        return address.split('.').reduce(function (value, part) {
            return value * 256 + Number(part);
        }, 0);
    }

    // [network / size, size] of each blocked IPv4 CIDR.
    const blocked = [];
    for (const cidr of config.blocked) {
        const parts = cidr.split('/');
        if (net.isIPv4(parts[0])) {
            const size = Math.pow(2, 32 - Number(parts.length > 1 ? parts[1] : 32));
            blocked.push([Math.floor(ipv4Value(parts[0]) / size), size]);
        }
    }

    function publicIPv4(address) {
        if (typeof address !== 'string' || !net.isIPv4(address)) return false;
        const value = ipv4Value(address);
        return !blocked.some(function (entry) {
            return Math.floor(value / entry[1]) === entry[0];
        });
    }

    // The eight 16-bit groups of an IPv6 literal, or null.
    function ipv6Groups(address) {
        if (typeof address !== 'string' || !net.isIPv6(address)) return null;
        let text = address.split('%')[0];
        let tail = null;
        const at = text.lastIndexOf(':');
        const last = text.slice(at + 1);
        if (net.isIPv4(last)) {
            const value = ipv4Value(last);
            tail = [Math.floor(value / 65536), value % 65536];
            text = text.slice(0, at + 1) + '0:0';
        }
        const parse = function (part) {
            return part === '' ? [] : part.split(':').map(function (group) {
                return parseInt(group, 16);
            });
        };
        const halves = text.split('::');
        const head = parse(halves[0]);
        const rest = halves.length > 1 ? parse(halves[1]) : [];
        const groups = head.concat(new Array(8 - head.length - rest.length).fill(0), rest);
        if (tail !== null) {
            groups[6] = tail[0];
            groups[7] = tail[1];
        }
        return groups;
    }

    function ipv4Of(high, low) {
        return [high >> 8, high & 255, low >> 8, low & 255].join('.');
    }

    // Whether an IPv6 address in a lookup answer is public. The mapped,
    // NAT64 and 6to4 forms count as the IPv4 address they carry; Teredo,
    // documentation and everything outside 2000::/3 are not public.
    function publicIPv6(address) {
        const g = ipv6Groups(address);
        if (g === null) return false;
        const zero = function (from, to) {
            return g.slice(from, to).every(function (group) {
                return group === 0;
            });
        };
        if (zero(0, 5) && g[5] === 0xffff) return publicIPv4(ipv4Of(g[6], g[7]));
        if (g[0] === 0x64 && g[1] === 0xff9b && zero(2, 6)) {
            return publicIPv4(ipv4Of(g[6], g[7]));
        }
        if (g[0] === 0x2002) return publicIPv4(ipv4Of(g[1], g[2]));
        if (g[0] < 0x2000 || g[0] > 0x3fff) return false;
        if (g[0] === 0x2001 && (g[1] < 0x200 || g[1] === 0xdb8)) return false;
        if (g[0] === 0x3fff && g[1] < 0x1000) return false;
        return true;
    }

    function isDns(address, port) {
        return config.dns_ip !== null && address === config.dns_ip && Number(port) === 53;
    }

    // `lookup` (dns.lookup or a caller's own) answering only when every
    // address is public, with the IPv4 entries alone.
    function guardLookup(lookup) {
        if (lookup[GUARDED]) return lookup;
        const guarded = function (hostname, options, callback) {
            if (typeof options === 'function') {
                callback = options;
                options = {};
            } else if (typeof options === 'number') {
                options = { family: options };
            }
            if (typeof callback !== 'function') {
                throw new TypeError('The "callback" argument must be a function');
            }
            const wantAll = Boolean(options && options.all);
            const query = Object.assign({}, options, { all: true });
            return lookup.call(dns, hostname, query, function (error, answer, family) {
                if (error) return callback(error);
                const entries = Array.isArray(answer)
                    ? answer
                    : [{ address: answer, family: family }];
                const kept = [];
                for (const entry of entries) {
                    const address =
                        entry !== null && typeof entry === 'object' ? entry.address : entry;
                    if (net.isIPv4(address)) {
                        if (!publicIPv4(address)) return callback(failure(DENIED));
                        kept.push({ address: address, family: 4 });
                    } else if (!publicIPv6(address)) {
                        return callback(failure(DENIED));
                    }
                }
                if (kept.length === 0) return callback(failure(DENIED));
                if (wantAll) return callback(null, kept);
                return callback(null, kept[0].address, 4);
            });
        };
        guarded[GUARDED] = true;
        return guarded;
    }

    // Checks what a connect call connects to, reading its arguments as net's
    // normalizeArgs does: (options[, cb]), (path[, cb]), (port[, host][, cb])
    // or the [options, cb] array net.connect and tls.connect pass on. Returns
    // the arguments to call on with; a name is then looked up through
    // guardLookup (the caller's own lookup, else dns.lookup).
    function checkConnect(args) {
        const list = Array.isArray(args[0]) ? args[0] : args;
        const first = list[0];
        const hasOptions = first !== null && typeof first === 'object';
        let target;
        if (hasOptions) {
            target = first;
        } else if (typeof first === 'string' && !(Number(first) >= 0)) {
            target = { path: first };
        } else {
            target = { port: first, host: typeof list[1] === 'string' ? list[1] : undefined };
        }
        if (target.path !== undefined && target.path !== null) throw failure(DENIED);
        const host =
            target.host === undefined || target.host === null || target.host === ''
                ? 'localhost'
                : String(target.host);
        if (isDns(host, target.port)) return args;
        const kind = net.isIP(host);
        if (kind === 6 || (kind === 4 && !publicIPv4(host))) throw failure(DENIED);
        if (kind === 4) return args;
        if (hasOptions) {
            const lookup = typeof first.lookup === 'function' ? first.lookup : dns.lookup;
            list[0] = Object.assign({}, first, { lookup: guardLookup(lookup) });
            return args;
        }
        const options = { port: target.port, host: host, lookup: guardLookup(dns.lookup) };
        const callback = list[list.length - 1];
        return typeof callback === 'function' ? [options, callback] : [options];
    }

    dns.lookup = guardLookup(dns.lookup);

    const socketConnect = net.Socket.prototype.connect;
    net.Socket.prototype.connect = function (...args) {
        return socketConnect.apply(this, checkConnect(args));
    };
    const netConnect = net.connect;
    const guardedNetConnect = function (...args) {
        return netConnect.apply(this, checkConnect(args));
    };
    net.connect = guardedNetConnect;
    net.createConnection = guardedNetConnect;
    net.Server.prototype.listen = function () {
        throw failure(NO_LISTEN);
    };

    const datagramConnect = dgram.Socket.prototype.connect;
    dgram.Socket.prototype.connect = function (...args) {
        if (!isDns(args[1], args[0])) throw failure(DENIED);
        return datagramConnect.apply(this, args);
    };
    const datagramSend = dgram.Socket.prototype.send;
    dgram.Socket.prototype.send = function (...args) {
        let connected = true;
        try {
            this.remoteAddress();
        } catch (error) {
            connected = false;
        }
        if (!connected) {
            // (msg[, offset, length], port, address[, callback])
            const rest = args.slice(1);
            const ranged =
                typeof rest[0] === 'number' &&
                typeof rest[1] === 'number' &&
                typeof rest[2] === 'number';
            const port = ranged ? rest[2] : rest[0];
            const address = ranged ? rest[3] : rest[1];
            if (!isDns(address, port)) throw failure(DENIED);
        }
        return datagramSend.apply(this, args);
    };
})(__CODEEXEC_CONFIG__);
"""


def _js_network_guard() -> str:
    """The lines at the top of a JavaScript run's script that install its
    network rules (_JS_NETWORK_GUARD)."""
    return _JS_NETWORK_GUARD.replace(
        "__CODEEXEC_CONFIG__", json.dumps(_network_guard_config())
    )


def _build_js_script(code: str, input_data: dict) -> str:
    """Build JS eval script."""
    input_json = json.dumps(input_data, default=str)
    escaped = (
        code.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )

    return f"""'use strict';
{_js_network_guard()}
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
        # nft runs only with network access on; off, nothing is loaded.
        table_loaded = CODE_EXECUTOR_ALLOW_NETWORK and _nftables_table_loaded()
        resp.media = {
            "status": "ok",
            "nsjail": NSJAIL_AVAILABLE,
            "python": PYTHON_PATH,
            "node": NODE_PATH,
            # null: runs can connect to every port.
            "egress_ports": _egress_ports(),
            # "off": CODE_EXECUTOR_ALLOW_NETWORK is off. "nftables": it is on,
            # and the table inet codeexec limits what runs reach.
            "network_guard": "nftables" if CODE_EXECUTOR_ALLOW_NETWORK else "off",
            # Whether that table is loaded (false when network_guard is "off").
            "network_table_loaded": table_loaded,
        }
        if CODE_EXECUTOR_ALLOW_NETWORK and not table_loaded:
            # Runs share the pod's network without the table: unhealthy.
            resp.media["status"] = "error"
            resp.status = falcon.HTTP_503


# With network access on, the table is loaded here, before any request, or the
# import fails and gunicorn's workers do not start.
_install_network_table()

app = falcon.App()
app.add_route("/execute", ExecuteResource())
app.add_route("/health", HealthResource())
