from __future__ import annotations

import pytest

from ee.agent_runtime.contracts import (
    ENGINE_GROUP,
    AnswerCheck,
    EngineChoice,
    ReplyFlags,
    RunState,
    StoredResult,
)
from ee.agent_runtime.python_driver import PythonDriver


class Host:
    """Plays the host: gives the scripted replies and writes ``state`` as it does.

    ``finish_after``: the step that sets ``must_finish``, as a budget would.
    """

    run_id = "run-1"

    def __init__(self, state: RunState, *replies: dict, finish_after: int = 0):
        self.state = state
        self.replies = list(replies)
        self.finish_after = finish_after
        self.asked: list[str | int] = []

    def ask(self, what):
        self.asked.append(what)
        # A driver that goes round in circles fails here and does not hang.
        assert len(self.asked) <= 10, f"no end: {self.asked}"

    async def call_model(self, purpose):
        self.ask(purpose)
        state = self.state
        state.calls += 1
        state.turns += purpose == "answer"
        state.final_done = state.final_done or purpose == "final"
        state.repairs += purpose == "repair"
        state.last = ReplyFlags(state.calls, **self.replies.pop(0))
        return state.last

    async def run_step(self, call):
        self.ask(call)
        assert call == self.state.last.call and self.state.last.tool_calls
        self.state.stepped = call
        self.state.must_finish = self.state.must_finish or call == self.finish_after
        return self.state.must_finish


TOOLS = {"tool_calls": 2}
EMPTY = {"empty": True}
GOOD = {"valid": True}
BAD = {"valid": False}


def test_contracts_expose_fixed_choice_profiles_and_frame_flags():
    assert EngineChoice().profile == "legacy"
    assert EngineChoice("python_v2", reason="setting").profile == "v2"
    assert (
        EngineChoice("omega", reason="setting", second_look=True).profile == "v2+look"
    )
    assert ReplyFlags(call=3, tool_calls=2).tool_calls == 2
    assert RunState(max_turns=4).max_repairs == 1
    assert AnswerCheck(ok=True, accepted=True).ok is True
    assert StoredResult("r1", "view", "receipt").handle == "r1"
    assert ENGINE_GROUP.get() is None


@pytest.mark.parametrize(
    ("replies", "asked", "result"),
    [
        pytest.param([{}], ["answer"], "done", id="plain answer"),
        pytest.param([GOOD], ["answer"], "done", id="checked answer"),
        pytest.param(
            [TOOLS, TOOLS, GOOD],
            ["answer", 1, "answer", 2, "answer"],
            "done",
            id="tools",
        ),
        pytest.param(
            [TOOLS, TOOLS, TOOLS, GOOD],
            ["answer", 1, "answer", 2, "answer", 3, "final"],
            "done",
            id="turn limit",
        ),
        pytest.param([BAD, GOOD], ["answer", "repair"], "done", id="repair"),
        pytest.param([BAD, BAD], ["answer", "repair"], "done", id="one repair only"),
        pytest.param([EMPTY, GOOD], ["answer", "final"], "done", id="empty once"),
        pytest.param([EMPTY, EMPTY], ["answer", "final"], "empty", id="empty twice"),
        pytest.param(
            [EMPTY, BAD, GOOD], ["answer", "final", "repair"], "done", id="all three"
        ),
    ],
)
async def test_a_run_from_the_start(replies, asked, result):
    host = Host(RunState(max_turns=3), *replies)
    assert await PythonDriver().drive(host) == result
    assert host.asked == asked


async def test_a_step_that_uses_up_the_budget_is_followed_by_the_final_call():
    host = Host(RunState(max_turns=9), TOOLS, TOOLS, GOOD, finish_after=2)
    assert await PythonDriver().drive(host) == "done"
    assert host.asked == ["answer", 1, "answer", 2, "final"]


async def test_no_repair_where_none_is_allowed():
    host = Host(RunState(max_turns=3, max_repairs=0), BAD)
    assert await PythonDriver().drive(host) == "done"
    assert host.asked == ["answer"]


def at(call, flags, **state):
    """The state after reply number ``call``, where an engine can be lost."""
    values = {"max_turns": 5, "calls": call, "turns": call, **state}
    return RunState(last=ReplyFlags(call, **flags), **values)


@pytest.mark.parametrize(
    ("state", "replies", "asked", "result"),
    [
        pytest.param(
            at(3, TOOLS, stepped=2), [GOOD], [3, "answer"], "done", id="open tool calls"
        ),
        pytest.param(
            at(3, TOOLS, stepped=3), [GOOD], ["answer"], "done", id="step finished"
        ),
        pytest.param(
            at(3, TOOLS, stepped=3, must_finish=True),
            [GOOD],
            ["final"],
            "done",
            id="step finished, budget used up",
        ),
        pytest.param(
            at(5, TOOLS, stepped=5), [GOOD], ["final"], "done", id="turns used up"
        ),
        pytest.param(at(3, GOOD), [], [], "done", id="answer is there"),
        pytest.param(at(3, BAD), [GOOD], ["repair"], "done", id="repair is due"),
        pytest.param(at(3, BAD, max_repairs=0), [], [], "done", id="no repair allowed"),
        pytest.param(at(4, BAD, repairs=1), [], [], "done", id="repaired already"),
        pytest.param(at(3, EMPTY), [GOOD], ["final"], "done", id="final is due"),
        pytest.param(
            at(4, EMPTY, final_done=True), [], [], "empty", id="final was empty"
        ),
        pytest.param(
            at(4, BAD, final_done=True), [GOOD], ["repair"], "done", id="final is bad"
        ),
    ],
)
async def test_it_goes_on_where_a_lost_engine_stopped(state, replies, asked, result):
    """Nothing that was asked for or run before is asked for or run again."""
    host = Host(state, *replies)
    assert await PythonDriver().drive(host) == result
    assert host.asked == asked
