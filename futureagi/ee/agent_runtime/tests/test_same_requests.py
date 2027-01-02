"""The real engine: started as in production, and the same judge as the Python loop.

    OMEGA_ENGINE_REAL=1 python -m pytest ee/agent_runtime/tests/test_same_requests.py

This is why ``omega`` without the second look needs no benchmark of its own, and the
gate for every new Omega version. It needs Node 26 and the built bundle:
``OMEGA_ENGINE_NODE`` and ``OMEGA_ENGINE_BUNDLE``, or ``node`` on the path and
``omega-engine/dist/engine.mjs``. Without them it fails; it never passes for nothing.
"""

import asyncio
import os
import shutil
import time
from collections import Counter
from pathlib import Path

import pytest

from ee.agent_runtime import process as module
from ee.agent_runtime.contracts import EngineChoice, EngineFault
from ee.agent_runtime.omega_driver import drive_with_takeover, rank_memories
from ee.agent_runtime.process import OmegaProcess
from ee.agent_runtime.python_driver import PythonDriver
from ee.agent_runtime.tests.fake_engine import end
from ee.agent_runtime.tests.test_omega_driver import (
    Host,
    largest_ranking,
    python_with_look,
    random_script,
)
from ee.agent_runtime.tests.test_process import product_log, until, warm  # noqa: F401

pytestmark = [
    pytest.mark.exclusive,
    pytest.mark.skipif(
        os.environ.get("OMEGA_ENGINE_REAL") != "1",
        reason="needs Node and the engine bundle: set OMEGA_ENGINE_REAL=1",
    ),
]

BUNDLE = Path(module.__file__).parents[2] / "omega-engine" / "dist" / "engine.mjs"
OMEGA = EngineChoice("omega")


@pytest.fixture
def engine(settings, monkeypatch):
    """The two roles of the real engine, as ``get_process`` hands them out."""
    settings.OMEGA_ENGINE_NODE = (
        os.environ.get("OMEGA_ENGINE_NODE") or shutil.which("node") or ""
    )
    settings.OMEGA_ENGINE_BUNDLE = os.environ.get("OMEGA_ENGINE_BUNDLE") or str(BUNDLE)
    assert module.engine_files(), (
        f"no engine: node={settings.OMEGA_ENGINE_NODE!r}, "
        f"bundle={settings.OMEGA_ENGINE_BUNDLE!r}"
    )
    processes = {role: OmegaProcess(role) for role in ("run", "memory")}
    monkeypatch.setattr(module, "_processes", processes)
    yield processes
    for process in processes.values():
        end(process)


async def in_groups(work, seeds, size=20):
    for first in range(0, len(seeds), size):
        await asyncio.gather(*[work(seed) for seed in seeds[first : first + size]])


def hosts(seed, *, second_look=False):
    script, max_turns = random_script(seed)
    return [Host(script, max_turns=max_turns, second_look=second_look) for _ in "ab"]


@pytest.mark.parametrize("second_look", [False, True], ids=["plain", "second look"])
def test_1000_random_runs_make_the_same_requests(engine, second_look):
    takeovers, checks = Counter(), Counter()

    async def one(seed):
        plain, host = hosts(seed, second_look=second_look)
        loop = python_with_look if second_look else PythonDriver().drive
        expected = await loop(plain)
        result, record = await drive_with_takeover(host, OMEGA)
        takeovers[(record["takeover"] or {}).get("code")] += 1
        checks[host.log.count("check")] += 1
        assert (result, host.log) == (expected, plain.log), (seed, record)

    async def run():
        await warm(engine["run"])
        await in_groups(one, range(1000))

    asyncio.run(run())
    # Equal requests alone say nothing: a run that Python took over has them too.
    assert takeovers == {None: 1000}
    assert set(checks) == ({0, 1} if second_look else {0})
    assert engine["run"]._number == 1


@pytest.mark.parametrize("second_look", [False, True], ids=["plain", "second look"])
def test_the_engine_killed_at_a_random_call_changes_nothing(
    engine, monkeypatch, second_look
):
    monkeypatch.setattr(module, "_PAUSE_SECONDS", 0.0)
    process = engine["run"]
    takeovers = Counter()

    async def one(seed):
        plain, host = hosts(seed, second_look=second_look)
        looked, _ = hosts(seed, second_look=second_look)
        expected = [(await PythonDriver().drive(plain), plain.log)]
        if second_look:
            # Lost before its check, a run ends without one: Python makes none.
            expected.append((await python_with_look(looked), looked.log))
        call_model, moment = host.call_model, 1 + seed % 6

        async def call_and_kill(purpose):
            reply = await call_model(purpose)
            await asyncio.sleep(0.01)
            if host.state.calls == moment and process._generation.process:
                process._generation.process.kill()
            return reply

        host.call_model = call_and_kill
        result, record = await drive_with_takeover(host, OMEGA)
        takeovers[(record["takeover"] or {}).get("code")] += 1
        if "check" in host.log:
            expected = expected[-1:]
        assert (result, host.log) in expected, (seed, record)
        assert process._generation.open_runs >= 0

    async def run():
        for first in range(0, 100, 10):
            await warm(process)
            await in_groups(one, range(first, first + 10), size=10)

    asyncio.run(run())
    lost = sum(number for code, number in takeovers.items() if code)
    assert lost >= 10, takeovers
    assert "breach" not in takeovers and "bad_frame" not in takeovers
    assert process._number > 1


def test_the_engine_killed_after_its_check_changes_nothing(engine, monkeypatch):
    """The judge may have just refuted its verdict. The run must not end with that one."""
    monkeypatch.setattr(module, "_PAUSE_SECONDS", 0.0)
    process = engine["run"]
    checks = Counter()

    async def one(seed):
        plain, host = hosts(seed, second_look=True)
        expected = await python_with_look(plain)
        call_model = host.call_model

        async def call_and_kill(purpose):
            reply = await call_model(purpose)
            if purpose == "check":
                checks[reply.refuted] += 1
                child = process._generation
                child.process.kill()
                await until(lambda: child.gone)
            return reply

        host.call_model = call_and_kill
        before = checks.total()
        result, record = await drive_with_takeover(host, OMEGA)
        assert (result, host.log) == (expected, plain.log), (seed, record)
        code = (record["takeover"] or {}).get("code")
        assert code == ("engine_lost" if checks.total() > before else None)

    async def run():
        # Four that are refuted, two that hold, and one that the host answers itself.
        for seed in (6, 33, 34, 39, 0, 11, 1):
            await warm(process)
            await one(seed)

    asyncio.run(run())
    assert checks == {True: 4, False: 3}


def test_the_command_line_lets_both_roles_start_and_end(engine, product_log):  # noqa: F811
    async def run():
        for role, process in engine.items():
            child = await warm(process)
            connection = await process.connect()
            assert connection.engine_version == "1.0.0"
            connection.close()
            command = child.process.args
            assert "--permission" in command and command[-3] == role
            process.close()
            await until(child.ended.is_set)
            assert child.process.returncode == 0  # its stdin closed; nobody killed it
            assert not os.path.exists(child.folder)
            # Node itself says nothing, so a line in the log means something.
            assert child.other_lines == 0

    asyncio.run(run())
    assert "omega_engine_word" not in product_log.getvalue()


def test_a_broken_frame_ends_one_connection_and_prints_no_text(engine, product_log):  # noqa: F811
    async def run():
        process = engine["run"]
        child = await warm(process)
        for body in (b"MARKER is no JSON", b'{"type":"MARKER","protocol":1}'):
            connection = await process.connect()
            connection.writer.write(len(body).to_bytes(4, "big") + body)
            # Either an error code or the end of the connection, never an echo.
            answer = await asyncio.wait_for(connection.reader.read(), 10)
            assert b"MARKER" not in answer
            connection.close()
        host = Host([{"tool_calls": 2}])
        _, record = await drive_with_takeover(host, OMEGA)
        assert record["takeover"] is None and process._generation is child

    asyncio.run(run())
    assert "MARKER" not in product_log.getvalue()


def test_the_memory_child_finds_the_right_record(engine):
    texts = {
        "ship": "The launch model for the spring release is Falcon Large.",
        "food": "The team orders lunch on Fridays.",
        "zh": "模型 发布 时间 是 三月",
        "hi": "मॉडल की समीक्षा सोमवार को होती है",
    }
    records = [
        {"id": key, "text": text, "updated_at": "2026-01-01T00:00:00Z"}
        for key, text in texts.items()
    ]

    async def run():
        await warm(engine["memory"])
        assert (await rank_memories("launch model", records, 4))[0] == "ship"
        assert await rank_memories("launch model", records, 1) == ["ship"]
        assert (await rank_memories("发布", records, 4))[:1] == ["zh"]
        assert (await rank_memories("समीक्षा", records, 4))[:1] == ["hi"]
        # Long questions: 3,900 characters in 9,100 bytes, and more than 4,000 of both.
        assert (await rank_memories("发布 " * 1_300, records, 4))[:1] == ["zh"]
        assert (await rank_memories("lunch " * 2_000, records, 4))[:1] == ["food"]
        assert engine["memory"]._number == 1

    asyncio.run(run())


def test_largest_rankings_do_not_hold_up_a_run(engine, monkeypatch):
    waits = []
    ask = module.ProcessConnection.ask

    async def measured(connection, frame, seconds):
        begin = time.monotonic()
        try:
            return await ask(connection, frame, seconds)
        finally:
            if connection._process.role == "run":
                waits.append(time.monotonic() - begin)

    monkeypatch.setattr(module.ProcessConnection, "ask", measured)

    async def run():
        for process in engine.values():
            await warm(process)
        records = largest_ranking()

        async def rank():
            try:
                await rank_memories("word x", records, 1000)
                return "ranked"
            except EngineFault as fault:
                return fault.code

        async def keep_running():
            while not stop.is_set():
                host = Host([{"tool_calls": 3}] * 14, max_turns=15)
                _, record = await drive_with_takeover(host, OMEGA)
                assert record["takeover"] is None

        stop = asyncio.Event()
        running = asyncio.create_task(keep_running())
        found = Counter(await asyncio.gather(*[rank() for _ in range(20)]))
        stop.set()
        await running
        assert found["ranked"] >= 1, found
        assert set(found) <= {"ranked", "engine_busy"}, found

    asyncio.run(run())
    assert len(waits) > 30
    assert max(waits) < 1.0


def test_100_runs_that_begin_at_once_all_stay_with_the_engine(engine):
    """On a new child, whose first runs cost it the most. A model call takes 0.3 s here,
    which is less than a real one."""
    records = []

    async def one(seed):
        script, max_turns = random_script(seed)
        host = Host(
            lambda call, purpose: {**script(call, purpose), "seconds": 0.3},
            max_turns=max_turns,
        )
        records.append((await drive_with_takeover(host, OMEGA))[1])

    async def run():
        await warm(engine["run"])
        await in_groups(one, range(100), size=100)

    asyncio.run(run())
    assert Counter((r["takeover"] or {}).get("code") for r in records) == {None: 100}
    assert engine["run"]._number == 1
