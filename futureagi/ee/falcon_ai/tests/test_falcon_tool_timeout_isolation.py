"""Unit tests verifying timed-out Falcon DB tools do not starve subsequent tool calls."""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from ee.falcon_ai import agent as falcon_agent
from ee.falcon_ai.agent import _FALCON_DB_TOOL_EXECUTOR, AgentLoop


def test_falcon_db_tool_executor_is_non_thread_sensitive_and_bounded() -> None:
    wrapper = AgentLoop.__dict__["_execute_db_tool"]
    assert wrapper._thread_sensitive is False
    assert wrapper._executor is _FALCON_DB_TOOL_EXECUTOR
    assert AgentLoop._execute_tool.func is wrapper.func  # type: ignore[attr-defined]


def test_timed_out_db_tool_does_not_starve_subsequent_db_tool_calls() -> None:
    release_slow = threading.Event()
    loop_obj = object.__new__(AgentLoop)
    loop_obj.tool_context = SimpleNamespace(
        background_analysis=None,
        interactive_falcon_socket=False,
        workspace=None,
    )

    class _SlowTool:
        name = "slow_db_tool"
        uses_database = True

        def run(self, _params, _context):
            release_slow.wait(timeout=2.0)
            return SimpleNamespace(content="slow_done", is_error=False)

    class _FastTool:
        name = "fast_db_tool"
        uses_database = True

        def run(self, _params, _context):
            return SimpleNamespace(content="fast_ok", is_error=False)

    async def _exercise() -> tuple[bool, float, str]:
        timed_out = False
        try:
            await asyncio.wait_for(
                AgentLoop.__dict__["_execute_db_tool"](loop_obj, _SlowTool(), {}),
                timeout=0.05,
            )
        except TimeoutError:
            timed_out = True

        started = time.monotonic()
        fast_result = await asyncio.wait_for(
            AgentLoop.__dict__["_execute_db_tool"](loop_obj, _FastTool(), {}),
            timeout=0.5,
        )
        elapsed = time.monotonic() - started
        return timed_out, elapsed, fast_result.content

    try:
        with (
            patch(
                "ee.falcon_ai._compat.background_tool_denial",
                return_value=None,
            ),
            patch.object(
                falcon_agent,
                "authenticated_tool_scope",
                return_value=nullcontext(),
            ),
        ):
            timed_out, elapsed, content = asyncio.run(_exercise())
        assert timed_out is True
        assert content == "fast_ok"
        assert elapsed < 0.4
    finally:
        release_slow.set()
