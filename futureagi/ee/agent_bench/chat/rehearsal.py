"""A script that knows the way: it makes the calls that find the answer, then says the
answer in the first of its two wordings. It shows that a task can be solved from the
chat, through the loop, and what the shortest way costs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ee.agent_bench.chat.build import load_templates
from ee.agent_bench.chat.look import Look
from ee.agent_bench.chat.plan import UNSOLVABLE, Plan
from ee.agent_bench.chat.tools import Tools
from ee.agent_bench.scripted import READ_ON, Reply, text_of

Calls = list[tuple[str, dict[str, Any]]]


class Script:
    """``runner`` gives the world of a case. ``answer(plan, turn)`` can replace what is
    said, ``calls(plan, calls)`` what is called."""

    def __init__(
        self,
        cases: list[dict[str, Any]],
        runner: Any,
        answer: Callable[[Plan, int], str] | None = None,
        calls: Callable[[Plan, Calls], Calls] | None = None,
    ):
        self.cases = {case["id"]: case for case in cases}
        self.runner = runner
        self.answer = answer or (lambda plan, turn: plan.right[turn][0])
        self.calls = calls or (lambda plan, calls: calls)
        self._ways: dict[str, tuple[Plan, Calls]] = {}
        self._state: dict[str, dict[str, Any]] = {}
        for case in cases:
            self._ways[case["id"]] = self._way(case)

    def _way(self, case: dict[str, Any]) -> tuple[Plan, Calls]:
        world = self.runner.world(case)
        look = Look(world)
        try:
            plan = {**load_templates(), **UNSOLVABLE}[case["inputs"]["template"]].make(
                look
            )
            tools = Tools(world, plan.actor)
            plan.solve(tools)
        finally:
            look.close()
            self.runner.worlds.put_back()
        return plan, tools.log

    def __call__(self, run_id: str, request: dict[str, Any]) -> Reply:
        plan, way = self._ways[run_id.split(".")[0]]
        if not request.get("tools"):
            return Reply("Title")
        if not any(m["role"] in ("assistant", "tool") for m in request["messages"]):
            # The first question, also when an attempt is made again after a crash.
            self._state.pop(run_id, None)
        state = self._state.setdefault(run_id, {"made": 0, "turn": -1})
        steps = _steps(self.calls(plan, way))
        reply = plan.reply or {"say": "", "agrees": False, "most": 0}
        typed = [*plan.asks, *[reply["say"]] * reply["most"]]
        last = request["messages"][-1]
        # The host adds notes of its own as user messages. Those are no new turn.
        if last["role"] == "user" and state["turn"] + 1 < len(typed):
            if typed[state["turn"] + 1] in text_of(last):
                state["turn"] += 1
                if state["turn"] >= len(plan.asks) and reply["agrees"] and steps:
                    # The held call again.
                    state["made"] = min(state["made"], len(steps) - 1)
        if state["made"] < len(steps) and request.get("tool_choice") != "none":
            state["made"] += 1
            return Reply(tools=steps[state["made"] - 1])
        if further := self._read_on(run_id, request):
            return Reply(tools=[further])
        return Reply(self.answer(plan, min(state["turn"], len(plan.right) - 1)))

    def _read_on(
        self, run_id: str, request: dict[str, Any]
    ) -> tuple[str, dict[str, Any]] | None:
        """The next part of a long result, where the arm offers one, until the decisive
        text was there. So a rehearsal shows what an arm can know at all."""
        case = self.cases[run_id.split(".")[0]]
        decisive = (case.get("note") or {}).get("decisive")
        read = [text_of(m) for m in request["messages"] if m["role"] == "tool"]
        if not decisive or not read or request.get("tool_choice") == "none":
            return None
        more = READ_ON.findall(read[-1])
        if not more or all(any(text in part for part in read) for text in decisive):
            return None
        handle, path, offset = more[-1]
        arguments: dict[str, Any] = {"handle": handle, "offset": int(offset or 0)}
        return "read_result", {**arguments, **({"path": path} if path else {})}


def _steps(calls: Calls, at_once: int = 8) -> list[Calls]:
    """Calls of the same tool in a row go out together, as a model would send them."""
    steps: list[Calls] = []
    for call in calls:
        if steps and steps[-1][0][0] == call[0] and len(steps[-1]) < at_once:
            steps[-1].append(call)
        else:
            steps.append([call])
    return steps
