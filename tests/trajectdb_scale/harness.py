"""Shared plumbing of the TrajectDB scale suites. Standard library only.

Every suite starts its own ``trajectdb serve`` process on a port in
14430-14435 with a data directory under ``/tmp/tdb-scale-*``, applies the real
schema pack, runs, and removes both again. Nothing here is mocked.
"""

from __future__ import annotations

import atexit
import ctypes
import http.client
import importlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import types
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import quote, urlencode

# The schema pack is imported from the application tree: leave no bytecode there.
sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
TDB_PACKAGE = REPO / "futureagi" / "tracer" / "services" / "trajectdb"
HOST = "127.0.0.1"
PORTS = range(14430, 14436)
TMP_ROOT = Path("/tmp")
TMP_PREFIX = "tdb-scale-"
# The collector's and the backend's largest insert, 3.5 MiB.
MAX_CHUNK_BYTES = 3_670_016
_OK_ROWS = re.compile(rb"\AOK (\d+)")


class HarnessError(RuntimeError):
    """The harness itself could not go on. Not a failed gate."""


# Limits of the running profile, set by ``apply_limits``. The defaults suit a
# shared workstation.
LIMITS: Dict[str, float] = {"max_query_memory_mb": 512, "memory_limit_gb": 4.0, "min_disk_gb": 35.0, "min_free_memory_percent": 20}


def apply_limits(limits: Dict[str, float]) -> None:
    LIMITS.update({k: v for k, v in limits.items() if v is not None})


# -- process memory -----------------------------------------------------------


class _RusageInfoV4(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64)
        for name in (
            "user_time system_time pkg_idle_wkups interrupt_wkups pageins "
            "wired_size resident_size phys_footprint proc_start_abstime "
            "proc_exit_abstime child_user_time child_system_time "
            "child_pkg_idle_wkups child_interrupt_wkups child_pageins "
            "child_elapsed_abstime diskio_bytesread diskio_byteswritten "
            "qos_default qos_maintenance qos_background qos_utility qos_legacy "
            "qos_user_initiated qos_user_interactive billed_system_time "
            "serviced_system_time logical_writes lifetime_max_phys_footprint "
            "instructions cycles billed_energy serviced_energy "
            "interval_max_phys_footprint runnable_time"
        ).split()
    ]


def _darwin_memory(pid: int) -> Optional[Tuple[int, int]]:
    info = _RusageInfoV4()
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    if libproc.proc_pid_rusage(pid, 4, ctypes.byref(info)) != 0:
        return None
    return int(info.resident_size), int(info.phys_footprint)


def _linux_memory(pid: int) -> Optional[Tuple[int, int]]:
    try:
        text = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return None
    fields = dict(re.findall(r"^(\w+):\s+(\d+) kB$", text, re.M))
    rss = int(fields.get("VmRSS", 0)) * 1024
    anon = int(fields.get("RssAnon", 0)) * 1024
    return rss, anon or rss


def process_memory(pid: int) -> Optional[Tuple[int, int]]:
    """``(resident bytes, private bytes)`` of a process, or None if it is gone.

    Resident includes mapped segment files. The second number does not: it is
    the physical footprint on macOS and anonymous memory on Linux.
    """
    if sys.platform == "darwin":
        return _darwin_memory(pid)
    return _linux_memory(pid)


class MemoryMonitor:
    """Samples one process and stops it if it would endanger the host:
    too much memory of its own, or too little disk left for everybody."""

    def __init__(self, pid: int, limit_bytes: int, interval: float = 0.1) -> None:
        self.pid = pid
        self.limit = limit_bytes
        self.interval = interval
        self.samples: List[Tuple[float, int, int]] = []
        self.tripped = False
        self.reason = ""
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            memory = process_memory(self.pid)
            if memory is None:
                return
            self.samples.append((time.monotonic(), memory[0], memory[1]))
            if memory[1] > self.limit:
                self.reason = f"memory over {self.limit / 2**30:.0f} GB"
            elif len(self.samples) % 10 == 0 and shutil.disk_usage(TMP_ROOT).free < LIMITS["min_disk_gb"] * 2**30:
                self.reason = f"less than {LIMITS['min_disk_gb']:.0f} GB of disk left"
            if self.reason:
                self.tripped = True
                try:
                    os.kill(self.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    def peak(self, since: float = 0.0, until: float = float("inf")) -> Dict[str, float]:
        window = [s for s in list(self.samples) if since <= s[0] <= until]
        if not window:
            return {"rss_mb": 0.0, "footprint_mb": 0.0}
        return {
            "rss_mb": round(max(s[1] for s in window) / 2**20, 1),
            "footprint_mb": round(max(s[2] for s in window) / 2**20, 1),
        }

    def mean(self, since: float, until: float) -> Dict[str, float]:
        window = [s for s in list(self.samples) if since <= s[0] <= until]
        if not window:
            return {"rss_mb": 0.0, "footprint_mb": 0.0}
        return {
            "rss_mb": round(sum(s[1] for s in window) / len(window) / 2**20, 1),
            "footprint_mb": round(sum(s[2] for s in window) / len(window) / 2**20, 1),
        }


def host_state() -> Dict[str, Any]:
    """Load, swap and free memory of the host, so numbers can be judged."""
    state: Dict[str, Any] = {
        "platform": platform.platform(),
        "cpus": os.cpu_count(),
        "load_1m_5m_15m": [round(x, 1) for x in os.getloadavg()],
    }
    if sys.platform == "darwin":
        for key, command in (
            ("swap", ["sysctl", "-n", "vm.swapusage"]),
            ("memory_bytes", ["sysctl", "-n", "hw.memsize"]),
        ):
            done = subprocess.run(command, capture_output=True, text=True, check=False)
            state[key] = done.stdout.strip()
        done = subprocess.run(["memory_pressure", "-Q"], capture_output=True, text=True, check=False)
        found = re.search(r"free percentage:\s*(\d+)", done.stdout)
        state["memory_free_percent"] = int(found[1]) if found else None
    else:
        text = Path("/proc/meminfo").read_text()
        fields = dict(re.findall(r"^(\w+):\s+(\d+) kB$", text, re.M))
        total, free = int(fields["MemTotal"]), int(fields["MemAvailable"])
        state["memory_bytes"] = total * 1024
        state["memory_free_percent"] = round(100 * free / total)
    usage = shutil.disk_usage(TMP_ROOT)
    state["disk_free_gb"] = round(usage.free / 2**30, 1)
    return state


def refuse_unhealthy_host() -> Dict[str, Any]:
    state = host_state()
    min_free_percent, min_disk_gb = LIMITS["min_free_memory_percent"], LIMITS["min_disk_gb"]
    free = state.get("memory_free_percent")
    if free is not None and free < min_free_percent:
        raise HarnessError(f"only {free}% memory is free; not starting a server")
    if state["disk_free_gb"] < min_disk_gb:
        raise HarnessError(f"only {state['disk_free_gb']} GB disk is free; not starting a server")
    return state


# -- HTTP client --------------------------------------------------------------


class Reply:
    __slots__ = ("status", "headers", "body", "seconds", "sent_at", "done_at")

    def __init__(self, status: int, headers: Dict[str, str], body: bytes, sent_at: float, done_at: float) -> None:
        self.status = status
        self.headers = headers
        self.body = body
        self.sent_at = sent_at
        self.done_at = done_at
        self.seconds = done_at - sent_at

    @property
    def ok(self) -> bool:
        return self.status == 200

    @property
    def replayed(self) -> bool:
        return self.headers.get("x-idempotency-replayed") == "true"

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self.body)

    def rows(self) -> List[List[Any]]:
        if self.status != 200:
            raise HarnessError(f"HTTP {self.status}: {self.text[:500]}")
        return self.json()["data"]

    def server_seconds(self) -> Optional[float]:
        """What the server says the statement took, without the network."""
        if self.status != 200:
            return None
        payload = self.json()
        if "statistics" in payload:
            return float(payload["statistics"].get("elapsed") or 0.0)
        if "elapsed_ms" in payload:
            return float(payload["elapsed_ms"]) / 1000
        return None

    def inserted(self) -> Optional[int]:
        found = _OK_ROWS.match(self.body) if self.status == 200 else None
        return int(found[1]) if found else None


class Client:
    """One keep-alive connection. Not thread-safe: use one per thread."""

    def __init__(self, port: int, *, headers: Optional[Dict[str, str]] = None, timeout: float = 120.0) -> None:
        self.port = port
        self.headers = dict(headers or {})
        self.timeout = timeout
        self._conn: Optional[http.client.HTTPConnection] = None
        self.reconnects = 0

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def request(
        self,
        method: str,
        path: str,
        body: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        resend: bool = True,
    ) -> Reply:
        """Send once. ``resend`` allows one more try on a closed idle socket.

        The crash suite passes ``resend=False``: there an unanswered write must
        stay unanswered.
        """
        merged = {**self.headers, **(headers or {})}
        for attempt in (0, 1):
            reused = self._conn is not None
            if self._conn is None:
                self._conn = http.client.HTTPConnection(HOST, self.port, timeout=self.timeout)
            sent_at = time.perf_counter()
            try:
                self._conn.request(method, path, body=body, headers=merged)
                response = self._conn.getresponse()
                payload = response.read()
                done_at = time.perf_counter()
            except (http.client.HTTPException, OSError):
                self.close()
                if resend and reused and attempt == 0:
                    self.reconnects += 1
                    continue
                raise
            return Reply(
                response.status,
                {k.lower(): v for k, v in response.getheaders()},
                payload,
                sent_at,
                done_at,
            )
        raise AssertionError("unreachable")

    def sql(self, statement: str, *, params: Optional[Dict[str, Any]] = None, headers: Optional[Dict[str, str]] = None) -> Reply:
        """One statement on the ClickHouse route, answered as JSONCompact."""
        query = {"default_format": "JSONCompact", "output_format_json_quote_64bit_integers": "0"}
        for key, value in (params or {}).items():
            query[f"param_{key}"] = value if isinstance(value, str) else json.dumps(value)
        return self.request(
            "POST",
            "/?" + urlencode(query),
            statement.encode("utf-8"),
            {"Content-Type": "text/plain; charset=utf-8", **(headers or {})},
        )

    def rows(self, statement: str, **kwargs: Any) -> List[List[Any]]:
        return self.sql(statement, **kwargs).rows()

    def scalar(self, statement: str, **kwargs: Any) -> Any:
        return self.rows(statement, **kwargs)[0][0]

    def command(self, statement: str) -> Reply:
        """DDL or maintenance. Retries the short window after start in which
        the server is ready but its audit journal is not writable yet."""
        for delay in (0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 0.0):
            reply = self.request("POST", "/", statement.encode("utf-8"), {"Content-Type": "text/plain"})
            if reply.ok:
                return reply
            if reply.status < 500 or "audit intent unavailable" not in reply.text.lower() or not delay:
                break
            time.sleep(delay)
        raise HarnessError(f"HTTP {reply.status} for {statement[:120]!r}: {reply.text[:500]}")

    def atql(self, statement: str, *, read_only: bool = True, headers: Optional[Dict[str, str]] = None) -> Reply:
        """One statement on ``/api/v1/query``, the route for ATQL commands."""
        extra = {"Content-Type": "application/json"}
        if read_only:
            extra["X-TrajectDB-Read-Only"] = "1"
        return self.request(
            "POST", "/api/v1/query", json.dumps({"query": statement}).encode("utf-8"), {**extra, **(headers or {})}
        )

    def insert_body(self, table: str, body: bytes, key: Optional[str] = None, *, resend: bool = True) -> Reply:
        """One JSONEachRow insert, exactly as the collector sends it."""
        if len(body) > MAX_CHUNK_BYTES:
            raise HarnessError(f"insert of {len(body)} bytes is over the {MAX_CHUNK_BYTES} byte chunk limit")
        headers = {"Content-Type": "application/x-ndjson"}
        if key is not None:
            headers["Idempotency-Key"] = key
        return self.request(
            "POST", "/?query=" + quote(f"INSERT INTO {table} FORMAT JSONEachRow"), body, headers, resend=resend
        )

    def insert_rows(self, table: str, rows: Sequence[Dict[str, Any]], key: Optional[str] = None) -> int:
        """Insert in chunks under the limit and check every reply's row count."""
        done = 0
        for index, (body, count) in enumerate(chunk_rows(rows)):
            reply = self.insert_body(table, body, f"{key}:{index}" if key else None)
            if reply.inserted() != count:
                raise HarnessError(f"insert into {table}: HTTP {reply.status} {reply.text[:300]}")
            done += count
        return done

    def metric(self, name: str) -> float:
        text = self.request("GET", "/metrics").text
        found = re.search(rf"^{re.escape(name)} ([0-9.eE+-]+)$", text, re.M)
        return float(found[1]) if found else float("nan")


def encode_row(row: Dict[str, Any]) -> bytes:
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def chunk_rows(rows: Sequence[Dict[str, Any]], max_bytes: int = MAX_CHUNK_BYTES, max_rows: int = 10_000) -> Iterator[Tuple[bytes, int]]:
    lines: List[bytes] = []
    size = 0
    for row in rows:
        line = encode_row(row)
        if lines and (size + len(line) + 1 > max_bytes or len(lines) == max_rows):
            yield b"\n".join(lines), len(lines)
            lines, size = [], 0
        lines.append(line)
        size += len(line) + 1
    if lines:
        yield b"\n".join(lines), len(lines)


# -- server -------------------------------------------------------------------

_live_servers: List["Server"] = []
# Held while a server process is created, so that none can start after
# ``stop_everything`` decided that all of them must go.
_spawn_lock = threading.RLock()
_closing = False


def stop_everything() -> None:
    """Stop every server of this process and delete its files."""
    global _template, _closing
    _template = None
    with _spawn_lock:
        _closing = True
        processes = [s.process for s in _live_servers if s.process is not None and s.process.poll() is None]
        for process in processes:
            process.kill()
    for server in list(_live_servers):
        server.destroy()


atexit.register(stop_everything)


def install_signal_cleanup() -> None:
    """On Ctrl-C, SIGTERM and SIGHUP stop the servers, then leave at once.

    A normal exit would first wait for the suites' threads to finish.
    """

    def leave(signum: int, _frame: Any) -> None:
        stop_everything()
        os._exit(128 + signum)

    for name in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(name, leave)


def find_binary(explicit: Optional[str] = None) -> str:
    for candidate in (explicit, os.environ.get("TRAJECTDB_BIN"), str(REPO.parent / "bin" / "trajectdb"), shutil.which("trajectdb")):
        if candidate and os.access(candidate, os.X_OK) and os.path.isfile(candidate):
            return candidate
    raise HarnessError("no trajectdb binary: pass --binary or set TRAJECTDB_BIN")


def binary_version(binary: str) -> str:
    done = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30, check=True)
    return done.stdout.strip()


_ports_taken: set = set()
_ports_lock = threading.Lock()


def _take_port() -> int:
    """Reserve a port nobody listens on, also against this process's threads."""
    with _ports_lock:
        for port in PORTS:
            if port not in _ports_taken and _port_is_free(port):
                _ports_taken.add(port)
                return port
    raise HarnessError("no free port in 14430-14435")


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((HOST, port))
        except OSError:
            return False
    return True


def load_schema_modules() -> Tuple[Any, Any]:
    """The application's real ``apply_schema`` and ``retention`` modules.

    Loaded from their files under a private package name, so neither Django
    nor the package's own dependencies are needed.
    """
    name = "_fagi_trajectdb"
    if name not in sys.modules:
        package = types.ModuleType(name)
        package.__path__ = [str(TDB_PACKAGE)]  # type: ignore[attr-defined]
        sys.modules[name] = package
    return importlib.import_module(f"{name}.apply_schema"), importlib.import_module(f"{name}.retention")


class Server:
    def __init__(
        self,
        label: str,
        *,
        binary: Optional[str] = None,
        args: Sequence[str] = (),
        admin_key: Optional[str] = None,
    ) -> None:
        self.binary = find_binary(binary)
        self.root = TMP_ROOT / f"{TMP_PREFIX}{label}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.data = self.root / "data"
        self.work = self.root / "work"
        self.args = ["--max-query-memory-mb", str(int(LIMITS["max_query_memory_mb"])), "--drain-secs", "0", *args]
        self.admin_key = admin_key
        self.memory_limit = int(LIMITS["memory_limit_gb"] * 2**30)
        self.port = 0
        self.process: Optional[subprocess.Popen] = None
        self.monitor: Optional[MemoryMonitor] = None
        self.starts: List[float] = []
        self.peaks: List[Dict[str, float]] = []
        self.guard_tripped = False
        with _spawn_lock:
            if _closing:
                raise HarnessError("the run is being stopped")
            self.work.mkdir(parents=True)
            self._log = open(self.root / "server.log", "ab")  # noqa: SIM115 - closed in destroy
            _live_servers.append(self)

    # The admin key is only used by suites that turn authentication on.
    def client(self, *, headers: Optional[Dict[str, str]] = None, timeout: float = 120.0) -> Client:
        base = {"Authorization": f"Bearer {self.admin_key}"} if self.admin_key else {}
        return Client(self.port, headers={**base, **(headers or {})}, timeout=timeout)

    def start(self, timeout: float = 120.0) -> float:
        """Start on the same data directory and return the seconds to ready."""
        self._release_port()
        self.port = _take_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
        env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
        started = time.perf_counter()
        with _spawn_lock:
            if _closing:
                raise HarnessError("the run is being stopped")
            self.process = subprocess.Popen(
                [self.binary, "serve", "--data", str(self.data), "--bind", f"{HOST}:{self.port}", *self.args],
                stdout=self._log,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=str(self.root),
            )
        self.monitor = MemoryMonitor(self.process.pid, self.memory_limit)
        while True:
            if self.process.poll() is not None:
                raise HarnessError(f"server exited with {self.process.returncode}: {self.log_tail()}")
            probe = Client(self.port, timeout=5)
            try:
                if probe.request("GET", "/readyz").ok:
                    break
            except OSError:
                pass
            finally:
                probe.close()
            if time.perf_counter() - started > timeout:
                raise HarnessError(f"server was not ready in {timeout:.0f}s: {self.log_tail()}")
            time.sleep(0.02)
        seconds = time.perf_counter() - started
        self.starts.append(seconds)
        return seconds

    def apply_schema(self) -> List[Dict[str, object]]:
        apply_schema, _ = load_schema_modules()
        http_client = apply_schema.TrajectDBHTTP(f"http://{HOST}:{self.port}", api_key=self.admin_key or "")
        applied = apply_schema.SchemaApplier(http_client, TDB_PACKAGE / "schema").apply()
        if not applied or any(item["status"] != "applied" for item in applied):
            raise HarnessError(f"schema pack was not applied cleanly: {applied}")
        return applied

    def _release_port(self) -> None:
        with _ports_lock:
            _ports_taken.discard(self.port)

    def _retire_monitor(self) -> None:
        if self.monitor is not None:
            self.monitor.stop()
            self.peaks.append(self.monitor.peak())
            self.guard_tripped = self.guard_tripped or self.monitor.tripped
            self.monitor = None

    def kill9(self) -> None:
        """SIGKILL: no drain, no flush."""
        assert self.process is not None
        self.process.kill()
        self.process.wait()
        self._retire_monitor()

    def stop(self, timeout: float = 120.0) -> Optional[int]:
        if self.process is None:
            return None
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self._retire_monitor()
        return self.process.returncode

    def destroy(self) -> None:
        """Stop the server and delete everything it wrote."""
        self.stop(timeout=30)
        if not self._log.closed:
            self._log.close()
        # Never delete anything this harness did not create.
        if self.root.parent == TMP_ROOT and self.root.name.startswith(TMP_PREFIX):
            shutil.rmtree(self.root, ignore_errors=True)
        if self in _live_servers:
            _live_servers.remove(self)
            self._release_port()

    def log_tail(self, lines: int = 8) -> str:
        self._log.flush()
        return "\n".join((self.root / "server.log").read_text(errors="replace").splitlines()[-lines:])

    def disk_bytes(self) -> int:
        return tree_bytes(self.data)

    def disk_breakdown_mb(self) -> Dict[str, float]:
        """Allocated megabytes per entry of the data directory, largest first."""
        sizes = {entry.name: tree_bytes(entry) if entry.is_dir() else entry.lstat().st_blocks * 512 for entry in self.data.iterdir()}
        return {name: round(size / 1e6, 1) for name, size in sorted(sizes.items(), key=lambda item: -item[1]) if size >= 100_000}

    def peak(self) -> Dict[str, float]:
        """Highest memory seen across every start of this server."""
        every = list(self.peaks)
        if self.monitor is not None:
            every.append(self.monitor.peak())
        if not every:
            return {"rss_mb": 0.0, "footprint_mb": 0.0}
        return {key: max(p[key] for p in every) for key in ("rss_mb", "footprint_mb")}

    @contextmanager
    def measure(self) -> Iterator[Dict[str, Any]]:
        """Duration and memory peak of a block."""
        assert self.monitor is not None
        out: Dict[str, Any] = {}
        begun, started = time.monotonic(), time.perf_counter()
        before = process_memory(self.monitor.pid) or (0, 0)
        try:
            yield out
        finally:
            time.sleep(self.monitor.interval)
            out["seconds"] = round(time.perf_counter() - started - self.monitor.interval, 4)
            peak = self.monitor.peak(begun)
            out["peak_rss_mb"] = max(peak["rss_mb"], round(before[0] / 2**20, 1))
            out["peak_footprint_mb"] = max(peak["footprint_mb"], round(before[1] / 2**20, 1))
            out["rss_before_mb"] = round(before[0] / 2**20, 1)


# A data directory with the schema pack applied, copied instead of applying the
# pack again. Only the ci profile uses it: some 140 synced DDL statements take
# seconds per server.
_template: Optional[Server] = None


def prepare_template(binary: Optional[str] = None) -> None:
    """Apply the real schema pack once, on a server that is then stopped."""
    global _template
    if _template is None:
        server = Server("template", binary=binary)
        server.start()
        server.apply_schema()
        if server.stop() != 0:
            raise HarnessError(f"the template server did not stop cleanly: {server.log_tail()}")
        server._release_port()
        _template = server


@contextmanager
def running_server(label: str, *, before_start: Optional[Callable[[Server], Any]] = None, **kwargs: Any) -> Iterator[Server]:
    """A started server with the real schema pack applied, destroyed on exit."""
    server = Server(label, **kwargs)
    try:
        if before_start is not None:
            before_start(server)
        if _template is not None:
            shutil.copytree(_template.data, server.data)
        server.start()
        if _template is None:
            server.apply_schema()
        yield server
    finally:
        server.destroy()


def tree_bytes(path: Path) -> int:
    """Allocated bytes, as ``du`` counts them."""
    total = 0
    for folder, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_blocks * 512
            except OSError:
                pass  # compaction removed it meanwhile
    return total


# -- results ------------------------------------------------------------------


def percentile(values: Sequence[float], fraction: float) -> float:
    """Nearest-rank percentile: always a value that was really observed."""
    if not values:
        return float("nan")
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * fraction // 1))
    return ordered[int(rank) - 1]


def latency_ms(seconds: Sequence[float]) -> Dict[str, float]:
    if not seconds:
        return {"n": 0}
    return {
        "n": len(seconds),
        "p50": round(percentile(seconds, 0.50) * 1000, 2),
        "p95": round(percentile(seconds, 0.95) * 1000, 2),
        "p99": round(percentile(seconds, 0.99) * 1000, 2),
        "max": round(max(seconds) * 1000, 2),
        "mean": round(sum(seconds) / len(seconds) * 1000, 2),
    }


class Result:
    """What one suite measured.

    ``gate`` is a correctness check: one failure fails the run.
    ``target`` is a latency or size goal of the migration plan. It is written
    for a production host, so a miss is reported but does not fail the run.
    ``finding`` is a behaviour the migration has to know about.
    """

    def __init__(self, suite: str, title: str, profile: str, config: Dict[str, Any]) -> None:
        self.suite = suite
        self.title = title
        self.profile = profile
        self.config = config
        self.metrics: Dict[str, Any] = {}
        self.gates: List[Dict[str, Any]] = []
        self.targets: List[Dict[str, Any]] = []
        self.findings: List[str] = []
        self.host_before = host_state()
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._clock = time.perf_counter()
        self.error: Optional[str] = None

    def log(self, message: str) -> None:
        print(f"[{self.suite} {time.perf_counter() - self._clock:7.1f}s] {message}", flush=True)

    def gate(self, name: str, ok: bool, detail: Any = "") -> bool:
        self.gates.append({"name": name, "ok": bool(ok), "detail": str(detail)})
        self.log(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")
        return bool(ok)

    def equal(self, name: str, actual: Any, expected: Any) -> bool:
        return self.gate(name, actual == expected, f"got {actual}, expected {expected}")

    def target(self, name: str, value: float, limit: float, *, at_most: bool = True) -> None:
        met = value <= limit if at_most else value >= limit
        self.targets.append({"name": name, "value": value, "limit": limit, "at_most": at_most, "met": met})
        self.log(f"target {'met   ' if met else 'missed'}  {name}: {value} ({'<=' if at_most else '>='} {limit})")

    def finding(self, text: str) -> None:
        self.findings.append(text)
        self.log(f"finding: {text}")

    @property
    def passed(self) -> bool:
        return self.error is None and bool(self.gates) and all(g["ok"] for g in self.gates)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "suite": self.suite,
            "title": self.title,
            "profile": self.profile,
            "passed": self.passed,
            "error": self.error,
            "started_at": self.started_at,
            "seconds": round(time.perf_counter() - self._clock, 1),
            "config": self.config,
            "limits": dict(LIMITS),
            "metrics": self.metrics,
            "gates": self.gates,
            "targets": self.targets,
            "findings": self.findings,
            "host_before": self.host_before,
            "host_after": host_state(),
        }
