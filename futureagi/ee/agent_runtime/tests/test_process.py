"""The supervisor, with real child processes and real sockets."""

import asyncio
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

from ee.agent_runtime import omega_driver
from ee.agent_runtime import process as module
from ee.agent_runtime.contracts import EngineFault
from ee.agent_runtime.process import OmegaProcess
from ee.agent_runtime.tests.fake_engine import end, fake_process, make_ready, seen

BACKEND = Path(module.__file__).parents[2]

# These measure time, so nothing else of a test run may use the processor.
pytestmark = pytest.mark.exclusive


@pytest.fixture
def make():
    """Processes with the fake engine; at the end their children must be gone."""
    made = []

    def make(role="run", *options):
        made.append(fake_process(role, *options))
        return made[-1]

    yield make
    for process in made:
        end(process)


@pytest.fixture
def patient(monkeypatch):
    """For tests that are not about time: callers wait, however slow this machine is."""
    monkeypatch.setattr(module, "_CONNECT_SECONDS", 30.0)


async def warm(process, seconds=30.0):
    """Wait until a child is ready, however slow this machine is."""
    until = time.monotonic() + seconds
    while True:
        try:
            (await process.connect()).close()
            return process._generation
        except EngineFault:
            if time.monotonic() > until:
                raise
            await asyncio.sleep(0.1)


async def outcome(process, *, hold=0.0):
    """ "ok", or the code of the fault."""
    try:
        connection = await process.connect()
    except EngineFault as fault:
        return fault.code
    await asyncio.sleep(hold)
    connection.close()
    return "ok"


async def until(condition, seconds=10.0):
    end_of_wait = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end_of_wait, "it did not happen in time"
        await asyncio.sleep(0.02)


def alive(pid: int) -> bool:
    """Whether the process runs; a zombie does not."""
    if os.path.isdir("/proc/self"):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].strip()
        except OSError:
            return False
    else:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_the_limits_are_those_of_the_contract():
    assert module._PLACES == {"run": 128, "memory": 1}
    assert module._PLACE_SECONDS == {"run": 0.0, "memory": 1.0}
    assert module._CONNECT_SECONDS == 2.0
    assert module._OTHERS_FIRST_SECONDS < module._CONNECT_SECONDS / 2
    assert (module._FAULTS, module._FAULT_WINDOW) == (3, 30.0)
    assert module._OLD_CHILD_SECONDS == 60.0
    assert (module._STARTS, module._START_WINDOW, module._PAUSE_SECONDS) == (
        3,
        60.0,
        60.0,
    )


# ── The command, the environment, the folder ──


def test_the_command_is_that_of_the_contract(settings, tmp_path):
    node, real = tmp_path / "node", tmp_path / "real"
    node.touch()
    real.mkdir()
    (real / "engine.mjs").touch()
    (tmp_path / "linked").symlink_to(real)
    settings.OMEGA_ENGINE_NODE = str(node)
    settings.OMEGA_ENGINE_BUNDLE = str(tmp_path / "linked" / "engine.mjs")

    # Node opens the real path of a linked bundle, so that is the folder to allow.
    folder = real.resolve()
    assert OmegaProcess("memory")._command("/tmp/oe-1/s") == [
        str(node),
        "--max-old-space-size=256",
        "--no-warnings",
        "--permission",
        "--allow-net",
        f"--allow-fs-read={folder}",
        "--allow-fs-write=/tmp/oe-1",
        str(folder / "engine.mjs"),
        "--role",
        "memory",
        "--socket",
        "/tmp/oe-1/s",
    ]


@pytest.mark.parametrize("missing", ["OMEGA_ENGINE_NODE", "OMEGA_ENGINE_BUNDLE"])
def test_without_both_files_nothing_is_started(
    settings, monkeypatch, tmp_path, missing
):
    (tmp_path / "file").touch()
    settings.OMEGA_ENGINE_NODE = settings.OMEGA_ENGINE_BUNDLE = str(tmp_path / "file")
    setattr(settings, missing, "")
    # Only the settings count, and no variable can put another program in their place.
    monkeypatch.setenv(missing, sys.executable)
    monkeypatch.setenv("OMEGA_ENGINE_COMMAND", f"{sys.executable} -c pass")
    process = OmegaProcess("run")

    assert asyncio.run(outcome(process)) == "engine_not_installed"
    end(process)


def test_a_program_that_cannot_be_started_is_a_fault(settings, counted, tmp_path):
    (tmp_path / "file").touch()  # not executable
    settings.OMEGA_ENGINE_NODE = settings.OMEGA_ENGINE_BUNDLE = str(tmp_path / "file")
    process = OmegaProcess("run")

    assert asyncio.run(outcome(process)) == "engine_not_started"
    end(process)
    assert not counted()


@pytest.mark.parametrize("refused", ["omega-run-1", "omega-run-1-output"])
def test_a_machine_without_a_free_thread_loses_the_engine_only_once(
    make, monkeypatch, refused
):
    start = threading.Thread.start

    def refuse(thread):
        if thread.name == refused:
            raise RuntimeError("can't start new thread")
        start(thread)

    async def run():
        process = make()
        with monkeypatch.context() as patched:
            patched.setattr(threading.Thread, "start", refuse)
            assert await outcome(process) == "engine_not_started"
            first = process._generation
        child = await warm(process)
        assert child is not first and child.open_runs == 0
        if first is not None:
            await until(first.ended.is_set)
            assert not os.path.exists(first.folder)

    asyncio.run(run())


def test_the_child_gets_no_secret_and_a_private_folder(make, monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_KEY", "never-in-a-child")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "never-in-a-child")
    log = tmp_path / "log"
    child = asyncio.run(warm(make("run", "--log", log)))

    start = seen(log)[0]
    # The system itself adds these two on macOS and with a C locale.
    added = {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert set(start["environment"]) - added == {"PATH"}
    assert start["folder_mode"] == "0o700"
    assert stat.S_IMODE(os.stat(child.folder).st_mode) == 0o700


def test_a_long_temp_folder_does_not_break_the_socket(make, monkeypatch, tmp_path):
    long = tmp_path / ("d" * 90)
    long.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(long))
    process = make()

    child = asyncio.run(warm(process))

    assert len(child.socket_path) < 100
    assert process._number == 1


# ── Places ──


def test_128_runs_share_a_child_and_the_next_is_refused_at_once(make):
    async def run():
        process = make()
        await warm(process)
        held = await asyncio.gather(*[process.connect() for _ in range(128)])
        started = time.monotonic()
        assert await outcome(process) == "engine_busy"
        assert time.monotonic() - started < 0.5
        held[0].close()
        held[0].close()  # gives back one place, not two
        assert await outcome(process, hold=0.0) == "ok"
        assert process._generation.open_runs == 127
        for connection in held:
            connection.close()
        assert process._generation.open_runs == 0
        assert process._number == 1

    asyncio.run(run())


def test_the_memory_child_takes_one_at_a_time_and_the_next_waits_one_second(make):
    async def run():
        process = make("memory")
        await warm(process)
        first = await process.connect()
        started = time.monotonic()
        assert await outcome(process) == "engine_busy"
        assert 0.9 < time.monotonic() - started < 1.6

        asyncio.get_running_loop().call_later(0.4, first.close)
        assert await outcome(process) == "ok"

    asyncio.run(run())


# ── Starting ──


def test_a_slow_start_holds_nobody_up_and_serves_later_runs(make):
    """Children that need 5 s, for 1, 4 and 20 callers and for the memory role."""

    async def run():
        gaps, stop = [], asyncio.Event()

        async def tick():
            before = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.02)
                gaps.append(time.monotonic() - before)
                before = time.monotonic()

        async def callers(process, number):
            started = time.monotonic()
            codes = await asyncio.gather(*[outcome(process) for _ in range(number)])
            assert time.monotonic() - started < 3.5
            return Counter(codes)

        ticking = asyncio.create_task(tick())
        runs = {number: make("run", "--ready-delay", 5) for number in (1, 4, 20)}
        memory = make("memory", "--ready-delay", 5)
        codes = await asyncio.gather(*[callers(p, n) for n, p in runs.items()])
        assert codes == [{"engine_start_timeout": number} for number in runs]
        # One ranking after the other, each gives up on a start that goes on.
        assert await outcome(memory) == "engine_start_timeout"
        assert await outcome(memory) == "engine_start_timeout"

        for process in (*runs.values(), memory):
            await warm(process)
            assert process._number == 1
            assert not process._generation.faults
        stop.set()
        await ticking
        assert max(gaps) < 1.0

    asyncio.run(run())


def test_callers_wait_two_seconds_even_when_the_start_itself_hangs(make, monkeypatch):
    popen = subprocess.Popen

    def slow(*args, **kwargs):
        time.sleep(4)
        return popen(*args, **kwargs)

    async def run():
        process = make()
        monkeypatch.setattr(module.subprocess, "Popen", slow)
        started = time.monotonic()
        codes = await asyncio.gather(*[outcome(process) for _ in range(3)])
        assert codes == ["engine_start_timeout"] * 3
        assert 1.9 < time.monotonic() - started < 3.0
        monkeypatch.undo()
        await warm(process)
        assert process._number == 1

    asyncio.run(run())


def test_a_child_that_never_gets_ready_is_ended_and_replaced(
    make, patient, monkeypatch
):
    monkeypatch.setattr(module, "_START_SECONDS", 0.5)

    async def run():
        process = make("run", "--ready-delay", 3600, "--ignore-stdin")
        assert await outcome(process) == "engine_not_ready"
        first = process._generation
        await until(first.ended.is_set)
        assert not alive(first.process.pid)
        process.options = []
        monkeypatch.undo()
        assert (await warm(process)).number == 2

    asyncio.run(run())


def test_after_three_starts_in_a_minute_there_is_a_pause(make, patient, monkeypatch):
    async def run():
        process = make("run", "--exit-at-start")
        assert [await outcome(process) for _ in range(5)] == [
            "engine_not_ready",
            "engine_not_ready",
            "engine_not_ready",
            "engine_paused",
            "engine_paused",
        ]
        assert process._number == 3
        assert 50 < process._pause_left() <= 60
        process.options = []
        monkeypatch.setattr(module, "_PAUSE_SECONDS", 0.0)
        assert (await warm(process)).number == 4

    asyncio.run(run())


def test_three_starts_in_a_longer_time_make_no_pause(make, patient, monkeypatch):
    monkeypatch.setattr(module, "_START_WINDOW", 0.0)

    async def run():
        process = make("run", "--exit-at-start")
        codes = {await outcome(process) for _ in range(4)}
        assert codes == {"engine_not_ready"}
        assert process._number == 4

    asyncio.run(run())


def in_threads(process, number):
    """Every thread with an event loop of its own, as the evals have."""
    together = threading.Barrier(number)
    codes = []

    def work():
        together.wait()
        codes.append(asyncio.run(outcome(process, hold=0.1)))

    threads = [threading.Thread(target=work) for _ in range(number)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return Counter(codes)


def test_20_threads_share_one_child_and_restart_it_once(make):
    process = make()
    first = asyncio.run(warm(process))
    assert in_threads(process, 20) == {"ok": 20}
    assert process._number == 1

    first.process.kill()
    assert first.ended.wait(10)
    codes = in_threads(process, 20)
    # A slow machine may need more than 2 s for the new child, but it is only one.
    assert set(codes) <= {"ok", "engine_start_timeout"}
    assert process._number == 2
    asyncio.run(warm(process))
    assert process._number == 2


# ── A place is never lost ──


@pytest.mark.parametrize("role", ["run", "memory"])
@pytest.mark.parametrize("phase", ["start", "hello"])
def test_a_cancel_while_connecting_gives_the_place_back(make, role, phase):
    async def run():
        process = make(role, "--hello-delay", 1.0)
        if phase == "start":
            process.options = ["--ready-delay", "1.5"]
        else:
            await warm(process)
        task = asyncio.create_task(process.connect())
        await asyncio.sleep(0.3)
        assert process._generation.open_runs == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process._generation.open_runs == 0
        # The next caller gets the place, on the same child.
        assert (await warm(process)).number == 1
        assert process._generation.open_runs == 0

    asyncio.run(run())


# ── Old children ──


def test_three_faults_bring_a_new_child_and_leave_open_runs_alone(make):
    async def run():
        process = make()
        first = await warm(process)
        connection = await process.connect()
        process.note_fault(first)
        process.note_fault(first)
        assert (await warm(process)) is first
        process.note_fault(first)

        assert (await warm(process)).number == 2
        await asyncio.sleep(1.5)  # longer than a child has to end
        # The old run goes on over its open connection.
        frame = await connection.ask(START, 10)
        assert frame == {"type": "model.call", "call": 1, "purpose": "answer"}
        assert first.process.poll() is None
        connection.close()
        await until(first.ended.is_set)
        assert first.process.returncode == 0  # it left by itself

    asyncio.run(run())


START = {
    "type": "run.start",
    "protocol": 1,
    "run_id": "r",
    "max_turns": 5,
    "max_repairs": 1,
    "second_look": False,
}


def test_faults_of_a_longer_time_do_not_add_up(make, monkeypatch):
    monkeypatch.setattr(module, "_FAULT_WINDOW", 0.2)

    async def run():
        process = make()
        child = await warm(process)
        for _ in range(4):
            process.note_fault(child)
            await asyncio.sleep(0.15)
        assert child.accepting

    asyncio.run(run())


def test_an_old_child_with_a_stuck_run_is_let_go_after_its_time(make, monkeypatch):
    monkeypatch.setattr(module, "_OLD_CHILD_SECONDS", 0.5)

    async def run():
        process = make()
        child = await warm(process)
        connection = await process.connect()
        for _ in range(3):
            process.note_fault(child)
        await until(child.ended.is_set)
        assert child.process.returncode == 0
        assert child.open_runs == 1
        with pytest.raises(EngineFault, match="engine_lost"):
            await connection.ask(START, 10)
        connection.close()

    asyncio.run(run())


def test_a_hung_child_is_killed_but_never_under_an_open_run(make, monkeypatch):
    monkeypatch.setattr(module, "_OLD_CHILD_SECONDS", 0.2)

    async def run():
        process = make("run", "--block", "--ignore-stdin")
        child = await warm(process)
        connection = await process.connect()
        for _ in range(3):
            with pytest.raises(EngineFault, match="engine_timeout"):
                await connection.ask(START, 0.1)
            process.note_fault(child)
        await asyncio.sleep(2.0)  # its stdin is closed and its time is over
        assert child.stdin is None
        assert child.process.poll() is None
        connection.close()
        await until(child.ended.is_set)
        assert child.process.returncode == -signal.SIGKILL
        assert not alive(child.process.pid)
        assert not os.path.exists(child.folder)

    asyncio.run(run())


def test_a_connection_that_has_ended_is_an_engine_fault_on_both_loops(make):
    import uvloop

    async def run():
        process = make()
        await warm(process)
        connection = await process.connect()
        connection.writer.transport.abort()
        await asyncio.sleep(0.1)
        for _ in range(2):
            with pytest.raises(EngineFault, match="engine_lost"):
                await connection.ask(START, 5)
        connection.close()

    asyncio.run(run())
    uvloop.run(run())


def test_closing_leaves_nothing_unsent_behind(make):
    async def run():
        process = make("memory", "--deaf")
        await warm(process)
        connection = await process.connect()
        connection.writer.write(b"x" * 1024 * 1024)
        transport = connection.writer.transport
        assert transport.get_write_buffer_size() > 0
        connection.close()
        assert transport.get_write_buffer_size() == 0

    asyncio.run(run())


def test_a_child_that_cannot_be_reached_is_replaced(make):
    async def run():
        process = make()
        child = await warm(process)
        os.unlink(child.socket_path)
        codes = [await outcome(process) for _ in range(3)]
        assert codes == ["engine_connect"] * 3
        assert (await warm(process)).number == 2

    import uvloop

    asyncio.run(run())
    uvloop.run(run())


@pytest.mark.parametrize(
    ("hello", "code"),
    [
        ({"protocol": 2}, "unsupported_protocol"),
        ({"protocol": True}, "unsupported_protocol"),
        ({"protocol": None}, "unsupported_protocol"),
        ({"type": "run.done"}, "bad_frame"),
        ({"role": "memory"}, "bad_frame"),
        ({"role": ["run"]}, "bad_frame"),
        ({"engine": "text of a customer " * 100}, "bad_frame"),
        ({"engine": 1}, "bad_frame"),
        ({"engine": {}}, "bad_frame"),
    ],
)
def test_a_wrong_hello_is_refused(make, patient, hello, code):
    async def run():
        process = make("run", "--hello", json.dumps(hello))
        assert await outcome(process) == code
        assert process._generation.open_runs == 0

    asyncio.run(run())


def test_a_child_without_hello_costs_two_seconds(make):
    async def run():
        process = make("run", "--no-hello", "--only-first")
        make_ready(process)
        started = time.monotonic()
        assert await outcome(process) == "engine_timeout"
        assert 1.9 < time.monotonic() - started < 3.0
        assert len(process._generation.faults) == 1
        assert await outcome(process) == "ok"

    asyncio.run(run())


def test_runs_that_begin_together_are_all_greeted_before_one_goes_on(make, tmp_path):
    """Else the work of the first ones keeps Node from taking the other connections."""
    log = tmp_path / "log"

    async def one(process):
        connection = await process.connect()
        await connection.ask(START, 10)
        connection.close()

    async def run():
        process = make("run", "--log", log, "--hello-delay", 0.02, "--later")
        make_ready(process)
        await asyncio.gather(*[one(process) for _ in range(10)])
        assert process._generation.greeting == 0

    asyncio.run(run())
    order = ["greeted" in event for event in seen(log) if {"greeted", "got"} & {*event}]
    assert order == [True] * 10 + [False] * 10


def test_a_connection_that_is_never_greeted_does_not_hold_up_the_others(make):
    async def run():
        process = make("run", "--no-hello", "--only-first")
        make_ready(process)
        silent = asyncio.create_task(outcome(process))
        await asyncio.sleep(0.1)
        started = time.monotonic()
        assert await outcome(process) == "ok"
        assert 0.4 < time.monotonic() - started < 1.2
        assert await silent == "engine_timeout"

    asyncio.run(run())


def test_a_caller_with_little_time_left_does_not_blame_the_child(make):
    async def run():
        process = make("run", "--no-hello")
        make_ready(process)
        with pytest.raises(EngineFault, match="engine_timeout"):
            await process.connect(time.monotonic() + 0.3)
        assert not process._generation.faults

    asyncio.run(run())


# ── Output of a child ──


@pytest.fixture
def product_log(monkeypatch, tmp_path):
    """What the logging of the product writes for this package, at its usual level."""
    import io
    import logging.config

    import structlog

    from tfc.logging.config import configure_structlog, get_logging_config

    monkeypatch.setenv("LOG_LEVEL", "INFO")
    config = get_logging_config(str(tmp_path))
    written = io.StringIO()
    before = structlog.get_config()
    configure_structlog(cache_logger_on_first_use=False)
    handler = logging.StreamHandler(written)
    formatter = dict(config["formatters"]["structured"])
    handler.setFormatter(formatter.pop("()")(**formatter))
    target = logging.getLogger("ee.agent_runtime")
    level, propagate = target.level, target.propagate
    target.addHandler(handler)
    target.setLevel(logging.INFO)
    target.propagate = False
    for part in (module, omega_driver):
        # The one from the import may have kept the configuration of an earlier test.
        monkeypatch.setattr(part, "logger", structlog.get_logger(part.__name__))
    yield written
    target.removeHandler(handler)
    target.setLevel(level)
    target.propagate = propagate
    structlog.configure(**before)


def lines_with(log, event):
    return [line for line in log.getvalue().splitlines() if event in line]


def test_only_the_fixed_words_of_a_child_are_passed_on(make, product_log):
    secret = "MARKER text of a customer"
    order = [secret, "unhandled", secret + " again", "ready or not", "crash"]

    async def run():
        said = [f"--say={text}" for text in order]
        process = make("run", "--complain", secret, *said)
        child = await warm(process)
        await until(lambda: len(lines_with(product_log, "omega_engine_word")) == 2)
        # The reader still reads: the child ends, and that is seen.
        end(process)
        assert child.gone

    asyncio.run(run())
    text = product_log.getvalue()
    assert "MARKER" not in text and "or not" not in text
    assert ["unhandled" in line for line in lines_with(product_log, "engine_word")] == [
        True,
        False,
    ]
    assert "crash" in lines_with(product_log, "engine_word")[1]
    others = lines_with(product_log, "omega_engine_output")
    lengths = (len(secret), len(secret), len(secret) + 6, 12)
    for line, length in zip(others, lengths, strict=True):
        assert "length" in line and str(length) in line and "run" in line
    assert "warning" in others[0]


def test_the_life_of_a_child_can_be_read_in_the_log(make, product_log):
    async def run():
        process = make("memory", "--ignore-stdin")
        for _ in range(3):
            child = await warm(process)
            process.note_fault(child)
            await until(child.ended.is_set)

    asyncio.run(run())
    starts, retired, ends = (
        lines_with(product_log, f"omega_engine_{event}")
        for event in ("start", "retired", "end")
    )
    assert len(starts) == len(retired) == len(ends) == 3
    assert "info" in starts[0] and "seconds" in starts[0]
    for line in (*retired, *ends):
        assert "warning" in line and "memory" in line and "generation" in line
    assert "faults" in retired[0] and "open_runs" in retired[0]
    assert "killed" in ends[0] and "-9" in ends[0]
    # With the third one it is known that none can start for a while.
    pauses = [line.split("pause_seconds")[1] for line in retired]
    assert ["0.0" in pause for pause in pauses] == [True, True, False]


def test_a_logging_error_does_not_stop_the_reader(make, monkeypatch):
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("no log today")

    monkeypatch.setattr(module, "logger", Broken())

    async def run():
        process = make("run", "--say=one", "--say=unhandled", "--say=two")
        child = await warm(process)
        await until(lambda: child.other_lines == 2)

    asyncio.run(run())


def test_the_end_is_told_after_the_last_line_was_read(make, monkeypatch):
    read = OmegaProcess._line

    def slowly(process, *line):
        time.sleep(0.3)
        read(process, *line)

    monkeypatch.setattr(OmegaProcess, "_line", slowly)
    process = make("run", "--say=last words")
    child = make_ready(process)
    end(process)
    assert (child.gone, child.other_lines) == (True, 1)


def test_a_line_without_an_end_takes_no_memory(make):
    async def run():
        process = make("run", "--flood-mb", 60)
        child = await warm(process)
        end(process, 60)
        assert child.other_lines == 1

    import tracemalloc

    tracemalloc.start()
    asyncio.run(run())
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 20 * 1024 * 1024


# ── The end ──


def test_after_close_nothing_is_left_and_nothing_is_started(make):
    async def run():
        process = make()
        child = await warm(process)
        connection = await process.connect()
        process.close()
        assert await outcome(process) == "engine_closed"
        await asyncio.sleep(0.3)
        assert child.process.poll() is None  # one run is still open
        connection.close()
        await until(child.ended.is_set)
        assert child.process.returncode == 0  # reaped, not a zombie
        assert not os.path.exists(child.folder)
        assert not process._children

    asyncio.run(run())


def test_when_python_ends_a_healthy_child_leaves_by_itself(make):
    """Also under an open run: nobody waits for it any more, and nothing is killed."""

    async def run():
        process = make()
        child = await warm(process)
        connection = await process.connect()
        process.leave()
        await until(child.ended.is_set)
        assert (child.process.returncode, child.open_runs) == (0, 1)
        connection.close()

    asyncio.run(run())


PARENT = """
import asyncio, os, signal, subprocess, sys, threading, time, types
sys.path.insert(0, {backend!r})
# The package's own __init__ needs Django, which is slow and has no part in this.
for name in ("ee", "ee.agent_runtime", "ee.agent_runtime.tests"):
    package = types.ModuleType(name)
    package.__path__ = [os.path.join({backend!r}, *name.split("."))]
    sys.modules[name] = package
from ee.agent_runtime import process as module
from ee.agent_runtime.contracts import EngineFault
from ee.agent_runtime.tests.fake_engine import fake_process

async def warm(process):
    while True:
        try:
            (await process.connect()).close()
            return process._generation
        except EngineFault as fault:
            if fault.code != "engine_start_timeout":
                raise

def say(*values):
    print("SAYS", *values, flush=True)  # log lines go to the same place
"""


class Parent:
    """A Python process of its own that has a child of the engine."""

    def __init__(self, body, **options):
        code = PARENT.format(backend=str(BACKEND)) + textwrap.dedent(body)
        # A parent that is killed cannot remove the socket folder of its child.
        self.folder = tempfile.mkdtemp(prefix="oe-parent-", dir="/tmp")
        self.process = subprocess.Popen(
            [sys.executable, "-c", code],
            env={**os.environ, "TMPDIR": self.folder},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            **options,
        )

    def line(self):
        for line in self.process.stdout:
            if line.startswith("SAYS "):
                return line.split()[1:]
        raise AssertionError("the parent ended without an answer")

    def go_on(self):
        self.process.stdin.write("\n")
        self.process.stdin.flush()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.process.kill()
        self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()
        shutil.rmtree(self.folder)


def gone(pid, seconds=10.0):
    until = time.monotonic() + seconds
    while alive(pid):
        if time.monotonic() > until:
            os.kill(pid, signal.SIGKILL)
            return False
        time.sleep(0.05)
    return True


@pytest.mark.parametrize("options", ["", "'--ignore-stdin', '--block'"])
def test_a_child_ends_with_its_parent_even_when_it_hangs(options):
    body = f"""
        async def main():
            process = fake_process("run", {options})
            child = await warm(process)
            say(child.process.pid, child.folder)
            await process.connect()  # a run that is still open
        asyncio.run(main())
    """
    with Parent(body) as parent:
        pid, folder = parent.line()
        started = time.monotonic()
        assert parent.process.wait(15) == 0
        assert time.monotonic() - started < 5
        assert gone(int(pid), 2)
        assert not os.path.exists(folder)


def test_a_child_ends_when_its_parent_is_killed():
    body = """
        child = asyncio.run(warm(fake_process()))
        say(child.process.pid)
        time.sleep(600)
    """
    with Parent(body) as parent:
        pid = int(parent.line()[0])
        parent.process.kill()
        assert gone(pid)


def test_a_sigterm_to_the_group_of_the_parent_leaves_the_child_up():
    body = """
        signal.signal(signal.SIGTERM, lambda *_: None)  # a worker that drains
        process = fake_process()
        async def main():
            child = await warm(process)
            say(child.process.pid)
            sys.stdin.readline()
            (await process.connect()).close()
            say(process._number, os.getpid())
        asyncio.run(main())
    """
    with Parent(body, start_new_session=True) as parent:
        pid = int(parent.line()[0])
        os.killpg(parent.process.pid, signal.SIGTERM)
        time.sleep(0.5)
        assert alive(pid)
        parent.go_on()
        assert parent.line()[0] == "1"  # still the first child, and it answers
        assert parent.process.wait(15) == 0
        assert gone(pid)


def test_a_forked_process_gets_its_own_child_and_does_not_keep_the_first(tmp_path):
    body = f"""
        process = fake_process()
        module._processes["run"] = process
        first = asyncio.run(warm(process))
        if os.fork():
            say("parent", first.process.pid)
            sys.stdin.readline()
            os._exit(0)  # no clean-up: only its end of the pipe closes
        second = asyncio.run(warm(module.get_process("run")))
        with open({str(tmp_path / "fork")!r}, "w") as file:
            file.write(f"{{second.process.pid}} {{second.number}} {{os.getpid()}}")
        time.sleep(600)
    """
    with Parent(body) as parent:
        first = int(parent.line()[1])
        until = time.monotonic() + 30
        while not (tmp_path / "fork").exists() or not (tmp_path / "fork").read_text():
            assert time.monotonic() < until
            time.sleep(0.05)
        second, number, worker = map(int, (tmp_path / "fork").read_text().split())
        try:
            assert (first != second, number) == (True, 1)
            assert alive(first)
            parent.go_on()
            parent.process.wait(10)
            assert gone(first, 5)
            assert alive(worker) and alive(second)
        finally:
            os.kill(worker, signal.SIGKILL)
        assert gone(second)


def test_a_fork_during_a_start_can_end_normally():
    body = """
        popen = subprocess.Popen
        def slow(*args, **kwargs):
            time.sleep(1.5)
            return popen(*args, **kwargs)
        module.subprocess.Popen = slow
        process = fake_process()
        threading.Thread(target=lambda: asyncio.run(warm(process))).start()
        time.sleep(0.5)
        pid = os.fork()
        if not pid:
            sys.exit(7)
        until = time.monotonic() + 8
        ended = (0, 0)
        while ended[0] == 0 and time.monotonic() < until:
            ended = os.waitpid(pid, os.WNOHANG)
            time.sleep(0.05)
        if ended[0] == 0:
            os.kill(pid, signal.SIGKILL)
        say(os.waitstatus_to_exitcode(ended[1]) if ended[0] else "hangs")
    """
    with Parent(body) as parent:
        assert parent.line() == ["7"]


# ── Counters ──


@pytest.fixture
def counted(monkeypatch):
    """A function that returns what was counted so far: {(name, *labels): value}."""
    from opentelemetry import metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(metrics, "get_meter_provider", lambda: provider)
    monkeypatch.setattr(metrics, "get_meter", provider.get_meter)

    def values():
        found = {}
        data = reader.get_metrics_data()
        for resource in data.resource_metrics if data else ():
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    for point in metric.data.data_points:
                        labels = tuple(sorted(point.attributes.items()))
                        found[metric.name, *labels] = point.value
        return found

    return values


def test_starts_ends_pauses_and_memory_are_counted(
    make, patient, counted, monkeypatch, tmp_path
):
    async def run():
        process = make("memory")
        child = await warm(process)
        memory = module.MEMORY_METRIC, ("role", "memory")
        if os.path.exists("/proc/self/statm"):
            await until(lambda: memory in counted())
            assert 2**20 < counted()[memory] < 2**28  # a small Python program
        # What Linux tells about a process: sizes in pages, the second is resident.
        (tmp_path / str(child.process.pid)).mkdir()
        (tmp_path / str(child.process.pid) / "statm").write_text("900 120 7 1 0 5 0")
        monkeypatch.setattr(module, "_PROC", str(tmp_path))
        await until(
            lambda: counted().get((module.STARTS_METRIC, ("role", "memory"))) == 1
        )
        page = os.sysconf("SC_PAGE_SIZE")
        assert counted()[memory] == 120 * page
        end(process)

        broken = make("run", "--exit-at-start")
        see_out = broken._see_out

        def late(child):
            # A busy machine: the keepers go on when all three starts are over.
            while broken._number < 3:
                time.sleep(0.01)
            see_out(child)

        broken._see_out = late
        for _ in range(4):
            await outcome(broken)
        # Told by the keeper of the third child, a moment after the caller knows.
        await until(lambda: (module.PAUSES_METRIC, ("role", "run")) in counted())
        end(broken)

    asyncio.run(run())
    ended = {k: v for k, v in counted().items() if k[0] != module.MEMORY_METRIC}
    assert ended == {
        (module.STARTS_METRIC, ("role", "memory")): 1,
        (module.ENDS_METRIC, ("how", "exited"), ("role", "memory")): 1,
        (module.STARTS_METRIC, ("role", "run")): 3,
        (module.ENDS_METRIC, ("how", "exited"), ("role", "run")): 3,
        (module.PAUSES_METRIC, ("role", "run")): 1,
    }
