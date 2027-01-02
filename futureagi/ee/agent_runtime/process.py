"""The child processes of the Omega engine: start, share, replace and end them.

There is one ``OmegaProcess`` per role and Python process, for all threads and event
loops. A *generation* is one child. Each child has a thread of its own, its keeper,
for everything that can take time: starting it, waiting for ``ready``, ending it,
removing its socket folder. Callers only count under a short lock. So nothing here
can hold up an event loop, and no cancel can keep a place from being given back.

A child ends when its stdin closes, so a healthy one cannot outlive this process. A
hung one does not see that. It is killed as soon as no run lives on it any more.
"""

from __future__ import annotations

import asyncio
import atexit
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import weakref
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from ee.agent_runtime.contracts import EngineFault
from ee.agent_runtime.wire import WireError, encode_frame, read_frame

logger = structlog.get_logger(__name__)

PROTOCOL = 1
_VERSION = re.compile(r"\d{1,5}\.\d{1,5}\.\d{1,5}([-+][0-9A-Za-z.-]{1,20})?")

# Open connections per child, and how long a caller waits for a free one. A ranking
# keeps its child busy, so the memory child takes one at a time.
_PLACES = {"run": 128, "memory": 1}
_PLACE_SECONDS = {"run": 0.0, "memory": 1.0}
# What one caller waits for start, connect and hello together. The start itself goes
# on for later callers.
_CONNECT_SECONDS = 2.0
_START_SECONDS = 30.0
# How long a run that has its hello lets others go first who still wait for theirs.
_OTHERS_FIRST_SECONDS = 0.5
# A shorter silence says nothing about the child: the caller had little time left.
_FAIR_SECONDS = 1.0
# This many faults within the window, and the next caller gets a new child.
_FAULTS, _FAULT_WINDOW = 3, 30.0
# After this many starts within the window, none for a while.
_STARTS, _START_WINDOW, _PAUSE_SECONDS = 3, 60.0, 60.0
# How long an old child with open runs keeps its stdin, and how long any child has
# to end after that before it counts as hung.
_OLD_CHILD_SECONDS = 60.0
_EXIT_SECONDS = 1.0

# A socket path may have 103 bytes on macOS and 107 on Linux.
_LONGEST_TEMP_FOLDER = 80
_WORDS = (b"ready", b"crash", b"unhandled")
_LOGGED_LINES = 20

STARTS_METRIC = "agent_runtime.child_starts"
ENDS_METRIC = "agent_runtime.child_ends"
PAUSES_METRIC = "agent_runtime.child_pauses"
MEMORY_METRIC = "agent_runtime.child_memory"
_DESCRIPTIONS = {
    STARTS_METRIC: "Engine children started, by role.",
    ENDS_METRIC: "Engine children ended, by role; how: exited or killed.",
    PAUSES_METRIC: "Times no engine child was started after too many starts.",
    "agent_runtime.breaches": "Runs in which the engine asked for a step out of order.",
}
_PROC = "/proc"


def count(name: str, **labels: str) -> None:
    """Add one, without ever raising: telemetry must not break a run or a child."""
    try:
        from opentelemetry import metrics

        metrics.get_meter("futureagi.agent_runtime").create_counter(
            name, unit="1", description=_DESCRIPTIONS[name]
        ).add(1, labels)
    except Exception:  # noqa: BLE001
        return


def _log(level: str, event: str, **fields: Any) -> None:
    """Log without ever raising: a keeper that ends early leaves its child behind."""
    try:
        getattr(logger, level)(event, **fields)
    except Exception:  # noqa: BLE001
        return


def engine_files() -> tuple[Path, Path] | None:
    """Node and the engine bundle as the settings name them, or None without both."""
    try:
        node = Path(str(getattr(settings, "OMEGA_ENGINE_NODE", "") or ""))
        bundle = Path(str(getattr(settings, "OMEGA_ENGINE_BUNDLE", "") or ""))
    except ImproperlyConfigured:
        return None
    # Node opens the real path of a linked bundle, and may read only its folder.
    return (node, bundle.resolve()) if node.is_file() and bundle.is_file() else None


@dataclass(eq=False)
class _Child:
    number: int
    # "" once it can be connected to, else the code of the fault. Running from the
    # start, so that a caller who gives up cannot cancel it for the others.
    ready: Future[str] = field(default_factory=Future)
    process: subprocess.Popen[bytes] | None = None
    stdin: int | None = None  # our end; closing it ends the child
    folder: str = ""
    said_ready: bool = False
    accepting: bool = True
    gone: bool = False  # it closed its output, so it has ended
    leave_now: bool = False  # this Python process ends
    open_runs: int = 0
    greeting: int = 0  # of them, those that have no hello yet
    faults: deque[float] = field(default_factory=lambda: deque(maxlen=_FAULTS))
    other_lines: int = 0
    ended: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self.ready.set_running_or_notify_cancel()

    @property
    def socket_path(self) -> str:
        return os.path.join(self.folder, "s")

    def close_stdin(self) -> None:
        end, self.stdin = self.stdin, None
        if end is not None:
            os.close(end)

    def destroy(self) -> bool:
        """End what is left of it and remove its folder; True if it had to be killed."""
        killed = False
        if self.process is not None:
            killed = self.process.poll() is None
            if killed:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                self.process.wait(1.0)
            except subprocess.TimeoutExpired:
                pass
        if self.folder:
            shutil.rmtree(self.folder, ignore_errors=True)
        return killed


class ProcessConnection:
    """One open run or ranking on a child that has said hello."""

    reader: asyncio.StreamReader
    engine_version: str

    def __init__(self, process: OmegaProcess, child: _Child):
        self._process = process
        self._child = child
        self._open = True
        self.writer: asyncio.StreamWriter | None = None

    async def greet(self, until: float) -> None:
        """Wait for the child, connect, and read its hello.

        Node takes new connections only between two pieces of its work, and the start of
        a run is a big one. When many runs begin at once, the first ones would keep the
        others from their hello until it is too late. So all are greeted first.
        """
        self._process.note_greeting(self._child, 1)
        try:
            await self._hello(until)
        finally:
            self._process.note_greeting(self._child, -1)
        until = min(until, time.monotonic() + _OTHERS_FIRST_SECONDS)
        while self._child.greeting and time.monotonic() < until:
            await asyncio.sleep(0.01)

    async def _hello(self, until: float) -> None:
        connecting = None
        try:
            async with asyncio.timeout(until - time.monotonic()):
                if code := await asyncio.wrap_future(self._child.ready):
                    raise EngineFault(code)
                connecting = time.monotonic()
                self.reader, self.writer = await asyncio.open_unix_connection(
                    self._child.socket_path
                )
                hello = await read_frame(self.reader, role=self._process.role)
        except TimeoutError:
            if connecting is None:
                raise EngineFault("engine_start_timeout") from None
            self._no_answer_since(connecting)
            raise EngineFault("engine_timeout") from None
        except asyncio.CancelledError:
            # The caller may have a limit of its own, shorter than ours.
            if connecting is not None:
                self._no_answer_since(connecting)
            raise
        except WireError as exc:
            self._process.note_fault(self._child)
            raise _wire_fault(exc) from exc
        except OSError as exc:
            self._process.note_fault(self._child)
            raise EngineFault("engine_connect") from exc
        version = hello.get("engine")
        if hello.get("type") != "hello" or hello.get("role") != self._process.role:
            code = "bad_frame"
        elif type(hello.get("protocol")) is not int or hello["protocol"] != PROTOCOL:
            code = "unsupported_protocol"
        elif not isinstance(version, str) or not _VERSION.fullmatch(version):
            code = "bad_frame"
        else:
            self.engine_version = version
            return
        self._process.note_fault(self._child)
        raise EngineFault(code)

    async def ask(self, frame: dict[str, Any], seconds: float) -> dict[str, Any]:
        """Send one frame and return the next one of the engine."""
        assert self.writer is not None
        role = self._process.role
        asked = time.monotonic()
        try:
            async with asyncio.timeout(seconds):
                self.writer.write(encode_frame(frame, role=role))
                return await read_frame(self.reader, role=role)
        except TimeoutError:
            self._no_answer_since(asked)
            raise EngineFault("engine_timeout") from None
        except asyncio.CancelledError:
            self._no_answer_since(asked)
            raise
        except WireError as exc:
            raise _wire_fault(exc) from exc
        except (OSError, RuntimeError) as exc:
            # uvloop answers a write to a connection that has ended with the latter.
            raise EngineFault("engine_lost") from exc

    def _no_answer_since(self, moment: float) -> None:
        if time.monotonic() - moment >= _FAIR_SECONDS:
            self._process.note_fault(self._child)

    def close(self) -> None:
        """Hang up, the only cancel the engine knows, and give the place back.

        It never waits: a child that has stopped reading would hold the caller for
        good, and a Stop that arrives while one waits is easily lost.
        """
        if not self._open:
            return
        self._open = False
        self._process.give_back(self._child)
        if self.writer is not None:
            self.writer.transport.abort()


def _wire_fault(exc: WireError) -> EngineFault:
    return EngineFault("engine_lost" if exc.code == "closed" else "bad_frame")


class OmegaProcess:
    """The children of one role: one that takes runs, and old ones until they end."""

    def __init__(self, role: str = "run") -> None:
        if role not in _PLACES:
            raise ValueError("role must be 'run' or 'memory'")
        self.role = role
        self._reset()
        _instances.add(self)

    def _reset(self) -> None:
        # Guards everything below and every field of a child. Held for counting only.
        self._changed = threading.Condition(threading.Lock())
        self._generation: _Child | None = None
        self._children: set[_Child] = set()  # all that have not ended yet
        self._number = 0
        self._starts: deque[float] = deque(maxlen=_STARTS)
        self._closed = False

    # ── For callers, on their event loops ──

    async def connect(self, deadline: float = math.inf) -> ProcessConnection:
        """A connection that has said hello, or ``EngineFault``: after 2 s at the
        latest, or at ``deadline`` (``time.monotonic``). Then the caller closes it."""
        free_until = min(deadline, time.monotonic() + _PLACE_SECONDS[self.role])
        while True:
            try:
                connection = ProcessConnection(self, self._take_place())
                break
            except EngineFault as fault:
                if fault.code != "engine_busy" or time.monotonic() >= free_until:
                    raise
            await asyncio.sleep(0.02)
        try:
            await connection.greet(min(deadline, time.monotonic() + _CONNECT_SECONDS))
        except BaseException:
            connection.close()
            raise
        return connection

    def _take_place(self) -> _Child:
        with self._changed:
            if self._closed:
                raise EngineFault("engine_closed")
            child = self._generation
            if child is None or not child.accepting:
                child = self._start()
            if child.open_runs >= _PLACES[self.role]:
                raise EngineFault("engine_busy")
            child.open_runs += 1
            return child

    def give_back(self, child: _Child) -> None:
        with self._changed:
            child.open_runs -= 1
            if not child.accepting:
                self._changed.notify_all()

    def note_greeting(self, child: _Child, change: int) -> None:
        with self._changed:
            child.greeting += change

    def note_fault(self, child: _Child) -> None:
        """A ready child could not be reached or did not answer in fair time.

        The memory child is given up at once: no run lives on it. A run child gets
        no new runs after three such faults; its open ones go on.
        """
        with self._changed:
            now = time.monotonic()
            child.faults.append(now)
            if self.role == "memory" or (
                len(child.faults) == _FAULTS and now - child.faults[0] <= _FAULT_WINDOW
            ):
                self._retire(child)

    def close(self) -> None:
        """Take no more runs. The children end once their last run has ended."""
        with self._changed:
            self._closed = True
            for child in self._children:
                self._retire(child)

    def leave(self) -> list[_Child]:
        """``close``, but without waiting for open runs. Returns who is still there."""
        self.close()
        with self._changed:
            for child in self._children:
                child.leave_now = True
            self._changed.notify_all()
            return list(self._children)

    # ── With the lock held ──

    def _start(self) -> _Child:
        if self._pause_left():
            raise EngineFault("engine_paused")
        child = _Child(self._number + 1)
        try:
            threading.Thread(
                target=self._keep,
                args=(child,),
                name=f"omega-{self.role}-{child.number}",
                daemon=True,
            ).start()
        except RuntimeError:
            # Python is on its way out, or this machine has no thread left.
            raise EngineFault("engine_not_started") from None
        self._starts.append(time.monotonic())
        self._number = child.number
        self._generation = child
        self._children.add(child)
        return child

    def _pause_left(self) -> float:
        """Seconds without a start, after too many of them in a short time."""
        starts = self._starts
        if len(starts) < _STARTS or starts[-1] - starts[0] > _START_WINDOW:
            return 0.0
        return max(0.0, starts[-1] + _PAUSE_SECONDS - time.monotonic())

    def _retire(self, child: _Child) -> None:
        child.accepting = False
        self._changed.notify_all()

    # ── The keeper of one child ──

    def _keep(self, child: _Child) -> None:
        self._bring_up(child)
        with self._changed:
            self._changed.wait_for(lambda: not child.accepting)
        self._see_out(child)

    def _bring_up(self, child: _Child) -> None:
        started = time.monotonic()
        code = self._spawn(child)
        with self._changed:
            if not code:
                self._changed.wait_for(
                    lambda: child.said_ready or not child.accepting, _START_SECONDS
                )
                code = "" if child.said_ready else "engine_not_ready"
            if code:
                child.accepting = False
        child.ready.set_result(code)
        _log(
            "warning" if code else "info",
            "omega_engine_start",
            role=self.role,
            generation=child.number,
            # "pid" is the name of our own process in every log line.
            engine_pid=child.process.pid if child.process else None,
            seconds=round(time.monotonic() - started, 3),
            error=code or None,
        )
        if child.process is not None:
            count(STARTS_METRIC, role=self.role)
            _watch_memory()

    def _see_out(self, child: _Child) -> None:
        with self._changed:
            wanted = self._closed
            # An older child would tell of the same pause once more.
            pause = self._pause_left() if child is self._generation else 0.0
        if not wanted:
            _log(
                "warning",
                "omega_engine_retired",
                role=self.role,
                generation=child.number,
                open_runs=child.open_runs,
                faults=len(child.faults),
                pause_seconds=round(pause, 1),
            )
            if pause:
                count(PAUSES_METRIC, role=self.role)
        with self._changed:
            self._changed.wait_for(
                lambda: child.gone or child.leave_now or not child.open_runs,
                _OLD_CHILD_SECONDS,
            )
            child.close_stdin()
            # Nothing else lives on a memory child that did not answer.
            hung = self.role == "memory" and bool(child.faults) and not child.gone
        if child.process is not None and not hung:
            try:
                child.process.wait(_EXIT_SECONDS)
            except subprocess.TimeoutExpired:
                with self._changed:
                    self._changed.wait_for(
                        lambda: child.leave_now or not child.open_runs
                    )
        killed = child.destroy()
        if child.process is not None:
            with self._changed:
                # What it printed last is still being read.
                self._changed.wait_for(lambda: child.gone, _EXIT_SECONDS)
            _log(
                "warning" if killed else "info",
                "omega_engine_end",
                role=self.role,
                generation=child.number,
                exit_code=child.process.returncode,
                killed=killed,
                other_output_lines=child.other_lines,
            )
            count(ENDS_METRIC, role=self.role, how="killed" if killed else "exited")
        with self._changed:
            self._children.discard(child)
        child.ended.set()

    def _spawn(self, child: _Child) -> str:
        """Start the program. Returns the code of the fault, or "" ."""
        try:
            folder = tempfile.gettempdir()
            if len(os.fsencode(folder)) > _LONGEST_TEMP_FOLDER:
                folder = "/tmp"
            child.folder = tempfile.mkdtemp(prefix="oe-", dir=folder)  # mode 0700
            command = self._command(child.socket_path)
            # A pipe of our own, known before the start: a process forked meanwhile
            # must be able to close its copy (``_forget_children``).
            childs_end, child.stdin = os.pipe()
            try:
                child.process = subprocess.Popen(
                    command,
                    stdin=childs_end,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    # Without a buffer there is no lock that a fork could inherit.
                    bufsize=0,
                    env={"PATH": os.environ.get("PATH", os.defpath)},
                    # A SIGTERM to our process group must not end it: the worker
                    # still finishes its runs.
                    start_new_session=True,
                )
            finally:
                os.close(childs_end)
            threading.Thread(
                target=self._read_output,
                args=(child,),
                name=f"omega-{self.role}-{child.number}-output",
                daemon=True,
            ).start()
        except EngineFault as fault:
            return fault.code
        except Exception as exc:  # noqa: BLE001
            _log(
                "warning",
                "omega_engine_not_started",
                role=self.role,
                error=type(exc).__name__,
            )
            return "engine_not_started"
        return ""

    def _command(self, socket_path: str) -> list[str]:
        """The command line of the child. Tests replace this method."""
        files = engine_files()
        if files is None:
            raise EngineFault("engine_not_installed")
        node, bundle = files
        return [
            str(node),
            "--max-old-space-size=256",
            # It warns about --allow-net on every start.
            "--no-warnings",
            "--permission",
            "--allow-net",
            f"--allow-fs-read={bundle.parent}",
            f"--allow-fs-write={os.path.dirname(socket_path)}",
            str(bundle),
            "--role",
            self.role,
            "--socket",
            socket_path,
        ]

    def _read_output(self, child: _Child) -> None:
        """Read what the child prints until it ends.

        Only the fixed words are passed on. Of any other line, only its length: it
        may hold customer text. No line is kept, however long it is.
        """
        assert child.process is not None and child.process.stdout is not None
        output = child.process.stdout
        start, length = b"", 0
        try:
            while chunk := output.read(4096):
                *lines, rest = chunk.split(b"\n")
                for line in lines:
                    self._line(child, (start + line)[:16], length + len(line))
                    start, length = b"", 0
                start, length = (start + rest)[:16], length + len(rest)
            if length:
                self._line(child, start, length)
        except (OSError, ValueError):
            pass
        finally:
            with self._changed:
                child.gone = True
                child.accepting = False
                self._changed.notify_all()
            output.close()

    def _line(self, child: _Child, start: bytes, length: int) -> None:
        if length > len(start) or start not in _WORDS:
            child.other_lines += 1
            if child.other_lines <= _LOGGED_LINES:
                _log(
                    "warning",
                    "omega_engine_output",
                    role=self.role,
                    generation=child.number,
                    length=length,
                    line=child.other_lines,
                )
        elif start == b"ready":
            with self._changed:
                child.said_ready = True
                self._changed.notify_all()
        else:
            _log(
                "warning",
                "omega_engine_word",
                role=self.role,
                generation=child.number,
                word=start.decode(),
            )

    # ── After a fork ──

    def _forget_children(self) -> None:
        """In a forked process: these children belong to the parent. An open copy of
        their stdin here would keep them alive when the parent has ended."""
        for child in self._children:
            child.close_stdin()
            if child.process is not None:
                if child.process.stdout is not None:
                    child.process.stdout.close()
                child.process.returncode = 0  # not ours to wait for
        self._reset()


_instances: weakref.WeakSet[OmegaProcess] = weakref.WeakSet()
_processes: dict[str, OmegaProcess] = {}
_processes_lock = threading.Lock()


def get_process(role: str = "run") -> OmegaProcess:
    """The children of this role that the whole Python process shares."""
    with _processes_lock:
        if role not in _processes:
            _processes[role] = OmegaProcess(role)
        return _processes[role]


def _after_fork() -> None:
    global _processes_lock  # noqa: PLW0603 - a forked child must not share the lock
    _processes_lock = threading.Lock()
    for process in list(_instances):
        process._forget_children()


os.register_at_fork(after_in_child=_after_fork)


@atexit.register
def _end_children(seconds: float = _EXIT_SECONDS) -> None:
    """A healthy child ends by itself when its stdin closes; a hung one is killed."""
    children = [child for process in list(_instances) for child in process.leave()]
    deadline = time.monotonic() + seconds
    for child in children:
        if not child.ended.wait(max(0.0, deadline - time.monotonic())):
            child.destroy()


# ── Memory of the children ──


def _resident_bytes(pid: int) -> int:
    with open(f"{_PROC}/{pid}/statm") as statm:
        return int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")


def _observe_memory(_options: Any = None) -> list[Any]:
    from opentelemetry.metrics import Observation

    found = []
    for process in list(_instances):
        for child in list(process._children):
            try:
                if child.process is not None:
                    value = _resident_bytes(child.process.pid)
                    found.append(Observation(value, {"role": process.role}))
            except (OSError, ValueError, IndexError):
                continue  # it has just ended, or this system has no /proc
    return found


_watched_provider: Any = None


def _watch_memory() -> None:
    """Report the resident memory of the children with every metrics export."""
    global _watched_provider  # noqa: PLW0603 - one watcher for each metrics provider
    try:
        from opentelemetry import metrics

        provider = metrics.get_meter_provider()
        if _watched_provider is provider:
            return
        _watched_provider = provider
        metrics.get_meter("futureagi.agent_runtime").create_observable_gauge(
            MEMORY_METRIC,
            callbacks=[_observe_memory],
            unit="By",
            description="Resident memory of the engine children, by role.",
        )
    except Exception:  # noqa: BLE001
        return
