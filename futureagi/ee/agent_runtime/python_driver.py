"""The loop in Python. It reads where the run stands from the host, so it can also
take over a run in the middle when the engine is lost."""

from __future__ import annotations

from typing import Literal

from ee.agent_runtime.contracts import TurnHost


class PythonDriver:
    async def drive(self, host: TurnHost) -> Literal["done", "empty"]:
        state = host.state
        if state.repairs:
            return "done"
        while True:
            last = state.last
            if last is None or (last.tool_calls and state.stepped >= last.call):
                over = state.must_finish or state.turns >= state.max_turns
                await host.call_model("final" if over else "answer")
            elif last.tool_calls:
                await host.run_step(last.call)
            elif last.empty and not state.final_done:
                await host.call_model("final")
            else:
                break
        if last.empty:
            return "empty"
        if last.valid is False and state.repairs < state.max_repairs:
            await host.call_model("repair")
        return "done"
