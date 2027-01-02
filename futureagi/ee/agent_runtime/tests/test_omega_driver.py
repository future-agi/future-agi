"""The driver against a fake engine in a real process, over a real socket."""

import asyncio
import functools
import json
import random
import subprocess
import sys
import textwrap
import threading
import time
import types
from collections import Counter
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import pytest

from ee.agent_runtime import omega_driver as module
from ee.agent_runtime import process as process_module
from ee.agent_runtime.contracts import (
    EngineChoice,
    EngineFault,
    ReplyFlags,
    RunState,
    TurnEnded,
)
from ee.agent_runtime.omega_driver import (
    OmegaDriver,
    drive_with_takeover,
    rank_memories,
)
from ee.agent_runtime.python_driver import PythonDriver
from ee.agent_runtime.tests.fake_engine import installed, make_ready, seen
from ee.agent_runtime.tests.test_process import (  # noqa: F401
    counted,
    product_log,
    until,
    warm,
)
from ee.agent_runtime.wire import encode_frame

BACKEND = Path(module.__file__).parents[2]
OMEGA = EngineChoice("omega")

# These measure time, so nothing else of a test run may use the processor.
pytestmark = pytest.mark.exclusive


class Host:
    """A host with replies from a script, and with the bookkeeping of the real one.

    ``script(call, purpose)`` gives the reply: its fields, an exception to raise, or
    seconds to take first. ``log`` holds every request, ``begun`` how many were made.
    """

    run_id = "run-1"

    def __init__(self, script=None, *, max_turns=5, second_look=False, **state):
        self.state = RunState(max_turns=max_turns, second_look=second_look, **state)
        if not callable(script):
            replies = dict(enumerate(script or [], start=1))
            self.script = lambda call, purpose: replies.get(call, {})
        else:
            self.script = script
        self.log = []
        self.finish = False

    async def call_model(self, purpose):
        state = self.state
        if purpose == "check" and (
            state.final_done or state.must_finish or state.turns >= state.max_turns
        ):
            # Nothing could follow from it, so the real host makes no model call.
            state.calls += 1
            return ReplyFlags(state.calls, refuted=False)
        state.calls += 1
        self.log.append(purpose)
        reply = self.script(state.calls, purpose)
        if isinstance(reply, BaseException):
            raise reply
        await asyncio.sleep(reply.get("seconds", 0))
        if purpose == "check":
            return ReplyFlags(state.calls, refuted=bool(reply.get("refuted")))
        tool_calls = reply.get("tool_calls", 0) if purpose == "answer" else 0
        state.turns += purpose == "answer"
        state.final_done = state.final_done or purpose == "final"
        state.repairs += purpose == "repair"
        self.finish = bool(reply.get("finish"))
        self.step = reply.get("step")
        state.last = ReplyFlags(
            state.calls,
            tool_calls=tool_calls,
            empty=bool(reply.get("empty")) and not tool_calls,
            valid=None if tool_calls else reply.get("valid", True),
        )
        return state.last

    async def run_step(self, call):
        state = self.state
        assert call == state.last.call and state.last.tool_calls
        assert state.stepped < call, "the same tools must not run twice"
        state.stepped = call
        self.log.append(f"step {call}")
        if isinstance(self.step, BaseException):
            raise self.step
        await asyncio.sleep(self.step or 0)
        state.must_finish = state.must_finish or self.finish
        return state.must_finish


def random_script(seed):
    """Replies that do not depend on which loop asks. Returns them and the turns."""
    chance = random.Random(seed)
    max_turns = chance.choice([1, 2, 3, 5, 15])
    tools = chance.random()
    empty = chance.choice([0, 0.1, 0.4])
    invalid = chance.choice([0, 0.3, 1])
    finish = chance.choice([0, 0.2])
    replies = {}

    def script(call, purpose):
        if (call, purpose) not in replies:
            replies[call, purpose] = {
                "tool_calls": chance.randint(1, 6) if chance.random() < tools else 0,
                "empty": chance.random() < empty,
                "valid": chance.random() >= invalid,
                "finish": chance.random() < finish,
                "refuted": chance.random() < 0.5,
            }
        return replies[call, purpose]

    return script, max_turns


async def python_with_look(host):
    """What a run with the second look is meant to do, written with the Python loop."""
    result = await PythonDriver().drive(host)
    last = host.state.last
    if last.empty or last.valid is False or host.state.repairs:
        return result
    if (await host.call_model("check")).refuted:
        await host.call_model("answer")
        result = await PythonDriver().drive(host)
    return result


def on_both_loops(work):
    """The API pods run on uvloop, the evals on asyncio."""
    import uvloop

    for factory in (asyncio.new_event_loop, uvloop.new_event_loop):
        with asyncio.Runner(loop_factory=factory) as runner:
            runner.run(work())


ANSWER = {"type": "model.call", "call": 1, "purpose": "answer"}


def model_call(call, purpose):
    return {"type": "model.call", "call": call, "purpose": purpose}


def run_done(calls, stop="answer"):
    return {"type": "run.done", "stop": stop, "model_calls": calls}


# ── A run ──


def test_both_loops_make_the_same_requests():
    async def one(seed, second_look):
        script, max_turns = random_script(seed)
        plain = Host(script, max_turns=max_turns, second_look=second_look)
        host = Host(script, max_turns=max_turns, second_look=second_look)
        loop = python_with_look if second_look else PythonDriver().drive
        expected = await loop(plain)
        result, record = await drive_with_takeover(host, OMEGA)
        assert record["takeover"] is None, (seed, host.log)
        assert (result, host.log) == (expected, plain.log), seed

    async def run():
        for first in range(0, 200, 20):
            seeds = range(first, first + 20)
            await asyncio.gather(*[one(seed, seed % 2 == 1) for seed in seeds])
        assert engine._number == 1 and engine._generation.open_runs == 0

    with installed("run") as engine:
        on_both_loops(run)


def test_only_counts_and_flags_are_sent(tmp_path):
    log = tmp_path / "log"
    host = Host(
        [{"tool_calls": 3}, {"valid": True}, {"refuted": True}, {"valid": False}, {}],
        second_look=True,
    )
    host.prompt = "MARKER text of a customer"
    with installed("run", "--log", log):
        assert asyncio.run(drive_with_takeover(host, OMEGA))[0] == "done"

    assert [event["got"] for event in seen(log) if "got" in event] == [
        {
            "type": "run.start",
            "protocol": 1,
            "run_id": "run-1",
            "max_turns": 5,
            "max_repairs": 1,
            "second_look": True,
        },
        {"type": "model.result", "call": 1, "tool_calls": 3, "empty": False},
        {"type": "step.result", "call": 1, "finish": False},
        {
            "type": "model.result",
            "call": 2,
            "tool_calls": 0,
            "empty": False,
            "valid": True,
        },
        {
            "type": "model.result",
            "call": 3,
            "tool_calls": 0,
            "empty": False,
            "refuted": True,
        },
        {
            "type": "model.result",
            "call": 4,
            "tool_calls": 0,
            "empty": False,
            "valid": False,
        },
        {
            "type": "model.result",
            "call": 5,
            "tool_calls": 0,
            "empty": False,
            "valid": True,
        },
    ]
    assert host.log == ["answer", "step 1", "answer", "check", "answer", "repair"]


def test_the_step_says_when_the_run_must_finish(tmp_path):
    host = Host([{"tool_calls": 1, "finish": True}])
    with installed("run", "--log", tmp_path / "log"):
        asyncio.run(drive_with_takeover(host, OMEGA))
    assert host.log == ["answer", "step 1", "final"]
    results = [e["got"] for e in seen(tmp_path / "log") if "got" in e]
    assert {"type": "step.result", "call": 1, "finish": True} in results


def test_the_result_comes_from_the_host_and_not_from_the_engine():
    cases = [
        ([{}], [ANSWER, "<read>", run_done(1, "empty")], "done"),
        (
            [{"empty": True}, {"empty": True}],
            [ANSWER, "<read>", model_call(2, "final"), "<read>", run_done(2)],
            "empty",
        ),
    ]
    for replies, frames, expected in cases:
        with installed("run", "--play", json.dumps(frames)):
            result, record = asyncio.run(drive_with_takeover(Host(replies), OMEGA))
            assert (result, record["takeover"]) == (expected, None)


def test_20_threads_with_their_own_loops_share_one_child():
    outcomes = []

    def work(seed):
        script, max_turns = random_script(seed)
        plain, host = (Host(script, max_turns=max_turns) for _ in range(2))
        asyncio.run(PythonDriver().drive(plain))
        _, record = asyncio.run(drive_with_takeover(host, OMEGA))
        outcomes.append((host.log == plain.log, record["takeover"]))

    with installed("run") as engine:
        threads = [threading.Thread(target=work, args=(n,)) for n in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert outcomes == [(True, None)] * 20
        assert engine._number == 1 and engine._generation.open_runs == 0


# ── The engine is not trusted ──


TWO_TOOLS = {"tool_calls": 2}
BREACHES = {
    "first number is not 1": ([], {}, [model_call(2, "answer")]),
    "number skipped": (
        [TWO_TOOLS],
        {},
        [ANSWER, "<read>", {"type": "step.call", "call": 1}, "<read>"]
        + [model_call(3, "answer")],
    ),
    "number repeated": (
        [TWO_TOOLS],
        {},
        [ANSWER, "<read>", {"type": "step.call", "call": 1}, "<read>", ANSWER],
    ),
    "step twice": (
        [TWO_TOOLS],
        {},
        [ANSWER, "<read>"] + [{"type": "step.call", "call": 1}, "<read>"] * 2,
    ),
    "step before any reply": ([], {}, [{"type": "step.call", "call": 0}]),
    "step without tool calls": (
        [{}],
        {},
        [ANSWER, "<read>", {"type": "step.call", "call": 1}],
    ),
    "step of another reply": (
        [TWO_TOOLS],
        {},
        [ANSWER, "<read>", {"type": "step.call", "call": 2}],
    ),
    "answer with open tool calls": (
        [TWO_TOOLS],
        {},
        [ANSWER, "<read>", model_call(2, "answer")],
    ),
    "answer after an answer": ([{}], {}, [ANSWER, "<read>", model_call(2, "answer")]),
    "answer after must_finish": (
        [{**TWO_TOOLS, "finish": True}],
        {},
        [ANSWER, "<read>", {"type": "step.call", "call": 1}, "<read>"]
        + [model_call(2, "answer")],
    ),
    "answer after the last turn": (
        [TWO_TOOLS],
        {"max_turns": 1},
        [ANSWER, "<read>", {"type": "step.call", "call": 1}, "<read>"]
        + [model_call(2, "answer")],
    ),
    "final first": ([], {}, [model_call(1, "final")]),
    "final with turns left": (
        [TWO_TOOLS],
        {},
        [ANSWER, "<read>", {"type": "step.call", "call": 1}, "<read>"]
        + [model_call(2, "final")],
    ),
    "final with open tool calls": (
        [TWO_TOOLS],
        {"max_turns": 1},
        [ANSWER, "<read>", model_call(2, "final")],
    ),
    "final after a usable answer on the last turn": (
        [{}],
        {"max_turns": 1},
        [ANSWER, "<read>", model_call(2, "final")],
    ),
    "final twice": (
        [{"empty": True}, {"empty": True}],
        {},
        [ANSWER, "<read>", model_call(2, "final"), "<read>", model_call(3, "final")],
    ),
    "final after a repair": (
        [{"valid": False}, {}],
        {"max_turns": 1},
        [ANSWER, "<read>", model_call(2, "repair"), "<read>", model_call(3, "final")],
    ),
    "repair of a usable answer": (
        [{}],
        {},
        [ANSWER, "<read>", model_call(2, "repair")],
    ),
    "repair twice": (
        [{"valid": False}, {"valid": False}],
        {},
        [ANSWER, "<read>", model_call(2, "repair"), "<read>", model_call(3, "repair")],
    ),
    "repair that is not allowed": (
        [{"valid": False}],
        {"max_repairs": 0},
        [ANSWER, "<read>", model_call(2, "repair")],
    ),
    "check without second look": (
        [{}],
        {},
        [ANSWER, "<read>", model_call(2, "check")],
    ),
    "check first": ([], {"second_look": True}, [model_call(1, "check")]),
    "check of an invalid answer": (
        [{"valid": False}],
        {"second_look": True},
        [ANSWER, "<read>", model_call(2, "check")],
    ),
    "check of an invalid answer that is not repaired": (
        [{"valid": False}],
        {"second_look": True, "max_repairs": 0},
        [ANSWER, "<read>", model_call(2, "check")],
    ),
    "check with open tool calls": (
        [TWO_TOOLS],
        {"second_look": True},
        [ANSWER, "<read>", model_call(2, "check")],
    ),
    "check after a step": (
        [TWO_TOOLS],
        {"second_look": True},
        [ANSWER, "<read>", {"type": "step.call", "call": 1}, "<read>"]
        + [model_call(2, "check")],
    ),
    "check of an empty answer": (
        [{"empty": True}, {"empty": True}],
        {"second_look": True},
        [ANSWER, "<read>", model_call(2, "final"), "<read>", model_call(3, "check")],
    ),
    "check twice": (
        [{}, {"refuted": False}],
        {"second_look": True},
        [ANSWER, "<read>", model_call(2, "check"), "<read>", model_call(3, "check")],
    ),
    "check after a repair": (
        [{"valid": False}, {}],
        {"second_look": True},
        [ANSWER, "<read>", model_call(2, "repair"), "<read>", model_call(3, "check")],
    ),
    "answer after a check that held": (
        [{}, {"refuted": False}],
        {"second_look": True},
        [ANSWER, "<read>", model_call(2, "check"), "<read>", model_call(3, "answer")],
    ),
    "end before any reply": ([], {}, [run_done(0)]),
    "end with open tool calls": ([TWO_TOOLS], {}, [ANSWER, "<read>", run_done(1)]),
    "end after a step": (
        [TWO_TOOLS],
        {},
        [ANSWER, "<read>", {"type": "step.call", "call": 1}, "<read>", run_done(1)],
    ),
    "end with an invalid answer": (
        [{"valid": False}],
        {},
        [ANSWER, "<read>", run_done(1)],
    ),
    "end with an empty answer": (
        [{"empty": True}],
        {},
        [ANSWER, "<read>", run_done(1)],
    ),
    "end with a wrong count": ([{}], {}, [ANSWER, "<read>", run_done(2)]),
}


@pytest.mark.parametrize("name", BREACHES)
def test_a_request_out_of_order_is_a_breach(name, tmp_path, product_log):  # noqa: F811
    replies, state, frames = BREACHES[name]
    log = tmp_path / "log"
    plain, host = Host(replies, **state), Host(replies, **state)
    expected = asyncio.run(PythonDriver().drive(plain))
    calls = sum(
        frame != "<read>" and frame["type"] == "model.call" and after == "<read>"
        for frame, after in pairwise(frames)
    )

    with installed("run", "--log", log, "--play", json.dumps(frames)) as engine:
        result, record = asyncio.run(drive_with_takeover(host, OMEGA))
        assert engine._generation.open_runs == 0
        # The engine saw its connection end, before any answer to the last request.
        deadline = time.monotonic() + 10
        while not any("closed" in event for event in seen(log)):
            assert time.monotonic() < deadline
            time.sleep(0.02)
    assert record["takeover"] == {"code": "breach", "at_call": calls}
    # Nothing was repeated and nothing left out. A check that was made stays made.
    without_check = [request for request in host.log if request != "check"]
    assert (result, without_check) == (expected, plain.log)
    # One alarm, with names and numbers only.
    alarms = [
        line
        for line in product_log.getvalue().splitlines()
        if "omega_engine_breach" in line
    ]
    assert len(alarms) == 1
    refused = next(frame for frame in reversed(frames) if frame != "<read>")
    assert "run-1" in alarms[0] and refused["type"] in alarms[0]


UNUSABLE = {
    "deep": "<deep>",
    "long number": "<long number>",
    "too large": "<too large>",
    "no json": "nope",
    "no utf-8": "\udcff\udcfe",
    "a list": [1],
    "no type": {},
    "type is a list": {"type": ["model.call"]},
    "unknown type": {"type": "model.stream", "call": 1},
    "purpose is a list": {"type": "model.call", "call": 1, "purpose": []},
    "purpose is an object": {"type": "model.call", "call": 1, "purpose": {}},
    "purpose is unknown": {"type": "model.call", "call": 1, "purpose": "think"},
    "purpose is step": {"type": "model.call", "call": 1, "purpose": "step"},
    "call is true": {"type": "model.call", "call": True, "purpose": "answer"},
    "call is a fraction": {"type": "model.call", "call": 1.0, "purpose": "answer"},
    "call is text": {"type": "model.call", "call": "1", "purpose": "answer"},
    "call is missing": {"type": "step.call"},
    "stop is a list": {"type": "run.done", "stop": [], "model_calls": 1},
    "stop is unknown": {"type": "run.done", "stop": "later", "model_calls": 1},
    "count is true": {"type": "run.done", "stop": "answer", "model_calls": True},
}


@pytest.mark.parametrize("after", [0, 1], ids=["first", "after a paid call"])
def test_an_unusable_frame_never_fails_a_run(after):
    async def run():
        for name, frame in UNUSABLE.items():
            host = Host([{}])
            engine.options = [
                "--play",
                json.dumps([ANSWER, "<read>"] * after + [frame]),
            ]
            await warm(engine)
            result, record = await drive_with_takeover(host, OMEGA)
            takeover = {"code": "bad_frame", "at_call": after}
            assert (result, record["takeover"]) == ("done", takeover), name
            assert host.log == ["answer"], name
            retire_now(engine)

    with installed("run", ready=False) as engine:
        engine._starts = NoPause()
        asyncio.run(run())


class NoPause(list):
    """Many children one after the other: here that is wanted."""

    def append(self, _moment):
        pass


def retire_now(engine):
    with engine._changed:
        engine._retire(engine._generation)


def test_whatever_the_engine_sends_only_an_engine_fault_comes_out():
    """Random values in every field, also where no test above has thought of one."""
    chance = random.Random(7)
    values = [None, True, False, 0, 1, 2, -1, 1.0, "", "answer", "final", "check"]
    values += ["model.call", "step.call", "run.done", "run.error", [], {}, [1], "1"]
    values += ["breach", {"a": 1}, 10**400]
    fields = ["type", "call", "purpose", "stop", "model_calls", "code"]

    async def run():
        for number in range(20_000):
            frame = {name: chance.choice(values) for name in fields}
            if number % 2:
                frame["type"] = chance.choice(["model.call", "step.call", "run.done"])
            state = RunState(max_turns=2, second_look=chance.random() < 0.5)
            if chance.random() < 0.7:
                state.calls = state.turns = 1
                state.last = ReplyFlags(1, tool_calls=chance.choice([0, 2]), valid=True)
            driver = OmegaDriver()
            try:
                request, _ = await driver._check(frame, state)
            except EngineFault as fault:
                assert fault.code in {"breach", "bad_frame", *module._ENGINE_ERRORS}
            else:
                assert request in (None, "step", *module._PURPOSES)

    with installed("run", ready=False):
        asyncio.run(run())


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("bad_frame", "bad_frame"),
        ("unsupported_protocol", "unsupported_protocol"),
        ("internal", "internal"),
        ("text of a customer", "internal"),
        ({}, "internal"),
        ([], "internal"),
        (None, "internal"),
    ],
)
def test_the_engine_gives_up_with_a_code_and_never_with_text(code, expected):
    frames = [ANSWER, "<read>", {"type": "run.error", "code": code}]
    with installed("run", "--play", json.dumps(frames)):
        host = Host([{}])
        result, record = asyncio.run(drive_with_takeover(host, OMEGA))
    assert record["takeover"] == {"code": expected, "at_call": 1}
    assert (result, host.log) == ("done", ["answer"])


@pytest.mark.parametrize("place", ["connect", "check"])
def test_a_mistake_of_our_own_does_not_cost_the_run(place, monkeypatch):
    async def broken(*_):
        raise ZeroDivisionError

    if place == "connect":
        monkeypatch.setattr(process_module.OmegaProcess, "connect", broken)
    else:
        monkeypatch.setattr(OmegaDriver, "_check", broken)
    host = Host([{}])
    with installed("run"):
        result, record = asyncio.run(drive_with_takeover(host, OMEGA))
    assert (result, host.log) == ("done", ["answer"])
    assert record["takeover"] == {"code": "internal", "at_call": 0}


# ── The engine is lost ──


def test_an_engine_that_ends_during_a_model_call_is_seen_after_it():
    """The API pods run on uvloop, which refuses to write to a connection that has
    ended in the meantime."""

    async def run():
        await warm(engine)
        host = Host([{"tool_calls": 1, "seconds": 0.5}])
        call_model = host.call_model

        async def lose_the_engine(purpose):
            if not host.log:
                engine._generation.process.kill()
            return await call_model(purpose)

        host.call_model = lose_the_engine
        result, record = await drive_with_takeover(host, OMEGA)
        assert (result, host.log) == ("done", ["answer", "step 1", "answer"])
        assert record["takeover"] == {"code": "engine_lost", "at_call": 1}

    with installed("run") as engine:
        on_both_loops(run)


@pytest.mark.parametrize("frame", range(8))
def test_a_crash_at_any_frame_changes_nothing(frame):
    replies = [TWO_TOOLS, {"tool_calls": 1}, {"valid": False}, {}]
    plain, host = Host(replies), Host(replies)
    expected = asyncio.run(PythonDriver().drive(plain))
    assert len(plain.log) == 6
    with installed("run", "--die-before-frame", frame) as engine:
        result, record = asyncio.run(drive_with_takeover(host, OMEGA))
        assert engine._generation.ended.wait(10)
        assert engine._generation.process.returncode == 70
    assert (result, host.log) == (expected, plain.log)
    # hello, answer, step, answer, step, answer, repair, done
    assert record["takeover"] == {
        "code": "engine_lost",
        "at_call": [0, 0, 1, 1, 2, 2, 3, 4][frame],
    }


def test_one_silent_connection_harms_no_other_run():
    async def run():
        runs = [Host([{"tool_calls": 1, "seconds": 0.5}]) for _ in range(20)]
        done = await asyncio.gather(*[drive_with_takeover(h, OMEGA) for h in runs])
        codes = Counter((r["takeover"] or {}).get("code") for _, r in done)
        assert codes == {None: 19, "engine_timeout": 1}
        assert {result for result, _ in done} == {"done"}
        assert all(host.log == ["answer", "step 1", "answer"] for host in runs)
        assert engine._number == 1 and engine._generation.accepting

    with installed("run", "--no-hello", "--only-first") as engine:
        asyncio.run(run())


def test_a_run_without_hello_goes_on_in_python_after_two_seconds():
    with installed("run", "--no-hello"):
        host = Host([{}])
        started = time.monotonic()
        result, record = asyncio.run(drive_with_takeover(host, OMEGA))
        waited = time.monotonic() - started
    assert 1.9 < waited < 3.0
    assert record["takeover"] == {"code": "engine_timeout", "at_call": 0}
    assert (result, host.log) == ("done", ["answer"])
    # It never told its version, so none is named.
    assert (record["engine"], record["version"]) == ("omega", None)
    assert record["engine_wait_seconds"] == pytest.approx(waited, abs=0.3)


def test_the_next_frame_may_take_ten_seconds(monkeypatch):
    assert module._FRAME_SECONDS == 10.0
    monkeypatch.setattr(module, "_FRAME_SECONDS", 1.2)

    async def run():
        for number in range(1, 4):
            host = Host([{}])
            started = time.monotonic()
            result, record = await drive_with_takeover(host, OMEGA)
            assert 1.1 < time.monotonic() - started < 2.5
            assert record["takeover"] == {"code": "engine_timeout", "at_call": 1}
            assert (result, host.log) == ("done", ["answer"])
            assert engine._generation.accepting is (number < 3)

    with installed("run", "--play", json.dumps([ANSWER, "<read>"])) as engine:
        asyncio.run(run())


# ── Endings that belong to the host ──


ERRORS = [
    TimeoutError("provider"),
    ConnectionResetError("provider"),
    OSError("provider"),
    EOFError("provider"),
    EngineFault("engine_lost"),
    ValueError("provider"),
    TurnEnded("confirmation"),
]


@pytest.mark.parametrize("error", ERRORS, ids=lambda error: type(error).__name__)
@pytest.mark.parametrize("place", ["model", "step"])
def test_an_error_of_the_host_leaves_unchanged_and_nothing_is_repeated(place, error):
    replies = [{"tool_calls": 1, "step": error}] if place == "step" else [error]
    host = Host(replies)
    record = {}
    with installed("run") as engine:
        with pytest.raises(type(error)) as raised:
            asyncio.run(drive_with_takeover(host, OMEGA, record))
        assert engine._generation.open_runs == 0
    assert raised.value is error
    assert host.log == (["answer", "step 1"] if place == "step" else ["answer"])
    assert record["takeover"] is None


def test_a_request_the_host_refuses_before_it_begins_is_a_takeover():
    """``agent.py`` checks the order once more and says it with an ``EngineFault``."""
    host = Host([{}])
    call_model = host.call_model
    refusals = [EngineFault("breach")]

    async def refuse_once(purpose):
        if refusals:
            raise refusals.pop()
        return await call_model(purpose)

    host.call_model = refuse_once
    with installed("run"):
        result, record = asyncio.run(drive_with_takeover(host, OMEGA))
    assert (result, host.log) == ("done", ["answer"])
    assert record["takeover"] == {"code": "breach", "at_call": 0}


@pytest.mark.parametrize("error", [RuntimeError("provider down"), TurnEnded("deleted")])
def test_the_takeover_is_on_record_when_the_run_fails_after_it(error):
    host = Host([TWO_TOOLS, error])
    record = {}
    with installed("run", "--die-before-frame", 3):
        with pytest.raises(type(error)) as raised:
            asyncio.run(drive_with_takeover(host, OMEGA, record))
    assert raised.value is error
    # An error report must not name our fault as the cause.
    assert error.__context__ is None and error.__cause__ is None
    assert record["takeover"] == {"code": "engine_lost", "at_call": 1}
    assert record["version"] == "1.0.0"
    assert host.log == ["answer", "step 1", "answer"]


@pytest.mark.parametrize("place", ["model", "step", "engine"])
def test_a_stop_ends_the_run_the_socket_and_nothing_else(place, tmp_path):
    options = {
        "model": [{"seconds": 60}],
        "step": [{"tool_calls": 1, "step": 60}],
        "engine": [{}],
    }
    frames = ["--play", json.dumps([ANSWER, "<read>"])] if place == "engine" else []
    log = tmp_path / "log"

    async def run():
        before = len([e for e in seen(log) if "closed" in e])
        host, record = Host(options[place]), {}
        task = asyncio.create_task(drive_with_takeover(host, OMEGA, record))
        await until(lambda: host.log[-1:] == [last])
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(asyncio.all_tasks()) == 1  # this one
        assert engine._generation.open_runs == 0
        await until(lambda: len([e for e in seen(log) if "closed" in e]) > before)
        await asyncio.sleep(0.1)
        assert host.log[-1] == last  # and Python did not go on
        assert record["takeover"] is None and record["version"] == "1.0.0"

    last = "step 1" if place == "step" else "answer"
    with installed("run", "--log", log, *frames) as engine:
        on_both_loops(run)


@types.coroutine
def telling(work, tell):
    """Await ``work``, and call ``tell`` with what it waits for each time it waits."""
    go_on = functools.partial(work.send, None)
    while True:
        try:
            waits_for = go_on()
        except StopIteration as end:
            return end.value
        tell(waits_for)
        try:
            go_on = functools.partial(work.send, (yield waits_for))
        except BaseException as error:  # noqa: BLE001 - ``work`` must see all of them
            go_on = functools.partial(work.throw, error)


@pytest.mark.parametrize("moment", ["while it waits", "as the wait ends"])
@pytest.mark.parametrize("role", ["run", "memory"])
def test_a_stop_at_any_moment_is_never_lost(role, moment):
    """One Stop for each ``await`` of the start, the work and the end of a run or a
    ranking. The second moment is the narrow one: what the run waits for is there, but
    the run has not gone on yet."""

    async def run_until(stop_at):
        """Returns how often it waited."""
        host = Host([{"tool_calls": 1}, {}])
        waits = made = 0

        def stop(*_):
            nonlocal made
            made = len(host.log)
            task.cancel()

        def tell(waits_for):
            nonlocal waits
            waits += 1
            if waits == stop_at:
                if moment == "as the wait ends" and waits_for is not None:
                    # Called before the task itself hears of it.
                    waits_for.add_done_callback(stop)
                else:
                    asyncio.get_running_loop().call_soon(stop)

        if role == "run":
            work = drive_with_takeover(host, OMEGA)
        else:
            work = rank_memories("q", memories(2), 2)
        task = asyncio.create_task(telling(work, tell))
        await asyncio.wait([task])
        assert engine._generation.open_runs == 0
        if waits < stop_at:
            assert task.exception() is None
        else:
            assert task.cancelled(), f"the Stop at wait {stop_at} was lost"
            assert len(host.log) == made
        return waits

    async def run():
        stop_at = 1
        while (waits := await run_until(stop_at)) >= stop_at:
            stop_at += 1
        # The start, the connection, the hello and each frame of the engine, and in a
        # run each piece of work of the host.
        assert waits >= (10 if role == "run" else 4)

    with installed(role, "--hello-delay", 0.02) as engine:
        on_both_loops(run)
        assert engine._number == 1


# ── The second look ──


def test_after_a_refuted_check_the_python_loop_asks_for_a_new_answer():
    replies = [{}, {"refuted": True}, TWO_TOOLS, {}]
    frames = [ANSWER, "<read>", model_call(2, "check"), "<read>", "<hang up>"]
    host = Host(replies, second_look=True)
    with installed("run", "--play", json.dumps(frames)):
        result, record = asyncio.run(drive_with_takeover(host, OMEGA))
    assert record["takeover"] == {"code": "engine_lost", "at_call": 2}
    # Not the verdict that the judge has just refuted.
    assert host.log == ["answer", "check", "answer", "step 3", "answer"]
    assert result == "done"


def test_after_a_check_that_held_the_answer_stands():
    frames = [ANSWER, "<read>", model_call(2, "check"), "<read>", "<hang up>"]
    host = Host([{}, {"refuted": False}], second_look=True)
    with installed("run", "--play", json.dumps(frames)):
        asyncio.run(drive_with_takeover(host, OMEGA))
    assert host.log == ["answer", "check"]


def test_a_reply_that_nobody_checks_may_be_looked_at_again():
    host = Host([{"valid": None}, {"refuted": False}], second_look=True)
    with installed("run"):
        _, record = asyncio.run(drive_with_takeover(host, OMEGA))
    assert (record["takeover"], host.log) == (None, ["answer", "check"])


# ── The record ──


def test_the_record_counts_the_time_of_the_engine_and_not_of_the_model():
    host = Host([{"seconds": 1.0, "tool_calls": 1, "step": 0.5}])
    with installed("run"):
        started = time.monotonic()
        _, record = asyncio.run(drive_with_takeover(host, OMEGA))
        took = time.monotonic() - started
    wait = record.pop("engine_wait_seconds")
    assert record == {"engine": "omega", "version": "1.0.0", "takeover": None}
    assert took > 1.5
    assert 0 < wait < took - 1.4


def test_python_v2_has_no_engine():
    host = Host([{"seconds": 0.1}])
    with installed("run", ready=False) as engine:
        result, record = asyncio.run(
            drive_with_takeover(host, EngineChoice("python_v2"))
        )
        assert engine._number == 0
    assert (result, record) == (
        "done",
        {
            "engine": "python_v2",
            "version": None,
            "takeover": None,
            "engine_wait_seconds": 0.0,
        },
    )


# ── Memory ──


def memories(number, size=5):
    return [
        {"id": f"m{index}", "text": "x" * size, "updated_at": "2026-01-01T00:00:00Z"}
        for index in range(number)
    ]


def test_memories_come_back_best_first_and_only_their_fields_are_sent(tmp_path):
    log = tmp_path / "log"
    records = [{**record, "owner": "MARKER"} for record in memories(3)]
    with installed("memory", "--log", log) as engine:
        assert asyncio.run(rank_memories("q", records, 2)) == ["m2", "m1"]
        assert engine._generation.open_runs == 0
    sent = next(event["got"] for event in seen(log) if "got" in event)
    assert sent == {
        "type": "memory.rank",
        "protocol": 1,
        "query": "q",
        "limit": 2,
        "records": memories(3),
    }


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        ({"type": "memory.ranked", "ids": ["m0", "of-somebody-else"]}, "breach"),
        ({"type": "memory.ranked", "ids": ["m0", "m0"]}, "breach"),
        ({"type": "memory.ranked", "ids": [0]}, "breach"),
        ({"type": "memory.ranked", "ids": [["m0"]]}, "breach"),
        ({"type": "memory.ranked", "ids": ["m0", "m1", "m2"]}, "breach"),
        ({"type": "memory.ranked", "ids": "m0"}, "bad_frame"),
        ({"type": "memory.ranked"}, "bad_frame"),
        ({"type": ["memory.ranked"], "ids": []}, "bad_frame"),
        ("<deep>", "bad_frame"),
        ({"type": "run.error", "code": "bad_frame"}, "bad_frame"),
        ({"type": "run.error", "code": "MARKER"}, "internal"),
        ({"type": "run.error", "code": {}}, "internal"),
        ("<hang up>", "engine_lost"),
    ],
)
def test_an_answer_that_was_not_asked_for_is_refused(
    answer,
    code,
    product_log,  # noqa: F811
    counted,  # noqa: F811
):
    with installed("memory", "--play", json.dumps([answer])) as engine:
        with pytest.raises(EngineFault) as raised:
            asyncio.run(rank_memories("q", memories(3), 2))
        assert engine._generation.open_runs == 0
    assert raised.value.code == code
    lines = product_log.getvalue()
    assert "somebody-else" not in lines and "MARKER" not in lines
    if code == "breach":
        assert lines.count("omega_engine_breach") == 1 and "memory" in lines
    else:
        assert lines.count("omega_memory_not_ranked") == 1 and code in lines
    # The breach of a run is counted with its record; a ranking has none.
    breaches = ("agent_runtime.breaches", ("engine", "omega"), ("surface", "memory"))
    assert counted().get(breaches) == (1 if code == "breach" else None)


def test_a_request_outside_the_limits_never_reaches_a_child():
    async def refused(query, records, limit):
        with pytest.raises(EngineFault, match="bad_request"):
            await rank_memories(query, records, limit)

    async def run():
        await refused("q", memories(1001), 5)
        await refused("q", memories(1000, size=600), 5)
        await refused("q", memories(1) + memories(1), 5)
        await refused("q", [{"id": 1, "text": "", "updated_at": ""}], 5)
        await refused("q", [{"id": "a", "updated_at": ""}], 5)
        await refused("q", memories(1), -1)
        await refused("q", memories(1), True)
        await refused(None, memories(1), 1)
        await refused("\ud800", memories(1), 1)  # half a character is no UTF-8
        assert engine._number == 0

    with installed("memory", ready=False) as engine:
        asyncio.run(run())


def largest_ranking():
    records = memories(1000, size=460)
    opening = module._rank_frame("word", records, 1000)
    size = len(encode_frame(opening, role="memory"))
    assert 500 * 1024 < size <= 512 * 1024 + 4
    return records


def test_a_long_question_is_ranked_by_its_beginning(tmp_path):
    log = tmp_path / "log"
    with installed("memory", "--log", log):
        for query in ("q" * 5_000, "模型" * 2_500):
            assert asyncio.run(rank_memories(query, memories(1), 1)) == ["m0"]
    # Characters, not bytes: a question in Chinese is no shorter than one in English.
    sent = [event["got"]["query"] for event in seen(log) if "got" in event]
    assert sent == ["q" * 4_000, "模型" * 2_000]


def timed(work):
    started = time.monotonic()
    work()
    return time.monotonic() - started


@pytest.mark.parametrize("option", ["--block", "--deaf"])
@pytest.mark.parametrize("outer", [None, 3.0], ids=["alone", "limit of the caller"])
def test_a_hung_memory_child_costs_three_seconds_and_is_killed(option, outer):
    """The limit of a caller begins a moment earlier than ours, so it ends first.
    ``--deaf`` leaves half a megabyte unsent."""

    async def run():
        engine.options = [option, "--ignore-stdin"]
        if engine._generation:
            retire_now(engine)
        hung = await asyncio.to_thread(make_ready, engine)
        ranking = rank_memories("q", largest_ranking(), 5)
        begin = time.monotonic()
        with pytest.raises((EngineFault, TimeoutError)):
            await (asyncio.wait_for(ranking, outer) if outer else ranking)
        assert 2.5 < time.monotonic() - begin < 3.8
        assert not hung.accepting and hung.open_runs == 0
        engine.options = []
        await until(hung.ended.is_set)
        assert hung.process.returncode == -9
        # The next one, of another user, works.
        await warm(engine)
        assert await rank_memories("q", memories(2), 2) == ["m1", "m0"]

    with installed("memory", ready=False) as engine:
        engine._starts = NoPause()
        on_both_loops(run)


def test_recall_answers_in_time_and_a_hung_child_is_replaced(monkeypatch):
    """With the real ``recall()``: it counts the database into its own limit, so it
    gives up on the ranking before we do."""
    from django.conf import settings

    from ee.falcon_ai.memory.recall import recall

    monkeypatch.setattr(settings, "OMEGA_ENGINE_MEMORY", True, raising=False)

    rows = [
        {
            "id": f"m{index}",
            "key": f"key {index}",
            "value": "x",
            "updated_at": datetime(2026, 1, 1, tzinfo=UTC),
        }
        for index in range(30)
    ]

    def slow_database(*_):
        time.sleep(1.0)
        return rows

    async def shown_today(context):
        return rows[:20]

    module = sys.modules["ee.falcon_ai.memory.recall"]
    monkeypatch.setattr(module, "shown_today", shown_today)
    monkeypatch.setattr(module, "newest_memories", slow_database)

    async def run():
        hung = engine._generation
        begin = time.monotonic()
        found = await recall(None, "question", 8_000, use_omega=True)
        assert time.monotonic() - begin < 4.0
        assert (found.ranked_by, found.entries[0]["id"]) == ("recency", "m0")
        engine.options = []
        await until(hung.ended.is_set)
        assert hung.process.returncode == -9

        await warm(engine)
        found = await recall(None, "question", 8_000, use_omega=True)
        # The fake engine puts the last one first.
        assert (found.ranked_by, found.matched[0]["id"]) == ("engine", "m29")

    with installed("memory", "--block", "--ignore-stdin") as engine:
        asyncio.run(run())


def test_a_stop_during_a_ranking_does_not_end_a_healthy_child():
    async def run():
        task = asyncio.create_task(rank_memories("q", memories(2), 2))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert engine._generation.open_runs == 0
        assert await rank_memories("q", memories(2), 2) == ["m1", "m0"]
        assert engine._number == 1

    with installed("memory", "--rank-delay", 0.6) as engine:
        asyncio.run(run())


def test_a_memory_child_that_starts_slowly_serves_the_next_ranking():
    async def run():
        codes = []
        for _ in range(12):
            try:
                assert await rank_memories("q", memories(2), 2) == ["m1", "m0"]
                break
            except EngineFault as fault:
                codes.append(fault.code)
        assert codes[0] == "engine_start_timeout"
        assert set(codes) == {"engine_start_timeout"}
        assert engine._number == 1

    with installed("memory", "--ready-delay", 2.5, ready=False) as engine:
        asyncio.run(run())


def test_a_ranking_takes_three_seconds_with_everything_before_it():
    """A place that is free after 0.9 s, a slow hello, and then silence."""

    async def run():
        held = await engine.connect()
        asyncio.get_running_loop().call_later(0.9, held.close)
        begin = time.monotonic()
        with pytest.raises(EngineFault, match="engine_timeout"):
            await rank_memories("q", memories(2), 2)
        assert 2.5 < time.monotonic() - begin < 3.8

    with installed("memory", "--hello-delay", 0.8, "--play", "[]") as engine:
        asyncio.run(run())


def test_largest_rankings_do_not_hold_up_a_run(monkeypatch):
    waits = []
    ask = process_module.ProcessConnection.ask

    async def measured(connection, frame, seconds):
        begin = time.monotonic()
        try:
            return await ask(connection, frame, seconds)
        finally:
            if connection._process.role == "run":
                waits.append(time.monotonic() - begin)

    monkeypatch.setattr(process_module.ProcessConnection, "ask", measured)

    async def run():
        records = largest_ranking()

        async def rank():
            try:
                return len(await rank_memories("word", records, 1000))
            except EngineFault as fault:
                return fault.code

        async def keep_running():
            while not stop.is_set():
                host = Host([TWO_TOOLS] * 14, max_turns=15)
                _, record = await drive_with_takeover(host, OMEGA)
                assert record["takeover"] is None

        stop = asyncio.Event()
        running = asyncio.create_task(keep_running())
        found = Counter(await asyncio.gather(*[rank() for _ in range(20)]))
        stop.set()
        await running
        assert found[1000] >= 1
        assert set(found) <= {1000, "engine_busy"}
        assert max(waits) < 1.0

    with installed("run"), installed("memory"):
        asyncio.run(run())


# ── The rest of the program ──


def test_everything_can_be_imported_without_falcon():
    code = """
        import sys
        class NoFalcon:
            def find_spec(self, name, path=None, target=None):
                if name.startswith("ee.falcon_ai"):
                    raise ImportError(name)
        sys.meta_path.insert(0, NoFalcon())
        import ee.agent_runtime.wire, ee.agent_runtime.process
        import ee.agent_runtime.omega_driver
        assert not [name for name in sys.modules if name.startswith("ee.falcon_ai")]
        print("imported")
    """
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.stdout.strip().endswith("imported"), done.stderr[-2000:]


def test_a_run_that_ends_while_python_ends_keeps_its_result():
    """Evals run in threads that Python waits for at its exit."""
    from ee.agent_runtime.tests.test_process import PARENT

    code = PARENT.format(backend=str(BACKEND)) + textwrap.dedent(
        """
        from ee.agent_runtime.contracts import EngineChoice, ReplyFlags, RunState
        from ee.agent_runtime.omega_driver import drive_with_takeover

        class Host:
            run_id = "r"
            state = RunState(max_turns=2)
            async def call_model(self, purpose):
                await asyncio.sleep(1.5)
                self.state.calls = self.state.turns = 1
                self.state.last = ReplyFlags(1, valid=True)
                return self.state.last

        engine = module._processes["run"] = fake_process()
        asyncio.run(warm(engine))
        def work():
            result, record = asyncio.run(
                drive_with_takeover(Host(), EngineChoice("omega"))
            )
            say(result, record["takeover"], record["version"])
        threading.Thread(target=work).start()
        time.sleep(0.5)
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert "SAYS done None 1.0.0" in done.stdout, done.stderr[-2000:]
