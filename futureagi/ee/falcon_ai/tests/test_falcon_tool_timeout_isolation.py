"""Unit tests verifying timed-out Falcon DB tools do not starve subsequent tool calls."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from asgiref.sync import SyncToAsync


def _falcon_agent_source() -> str:
    return (Path(__file__).resolve().parents[1] / "agent.py").read_text(
        encoding="utf-8"
    )


def test_falcon_db_tool_executor_is_non_thread_sensitive_and_bounded() -> None:
    src = _falcon_agent_source()
    assert "_FALCON_DB_TOOL_EXECUTOR" in src
    assert "thread_sensitive=False" in src
    assert "executor=_FALCON_DB_TOOL_EXECUTOR" in src


def test_timed_out_db_tool_does_not_starve_subsequent_db_tool_calls() -> None:
    src = _falcon_agent_source()
    use_non_sensitive = (
        "thread_sensitive=False" in src and "_FALCON_DB_TOOL_EXECUTOR" in src
    )
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="test-falcon-db")
    release_slow = threading.Event()

    def _run_tool_sync(tool, _params):
        if tool.name == "slow_db_tool":
            release_slow.wait(timeout=2.0)
            return SimpleNamespace(content="slow_done", is_error=False)
        return SimpleNamespace(content="fast_ok", is_error=False)

    wrapper = (
        SyncToAsync(_run_tool_sync, thread_sensitive=False, executor=pool)
        if use_non_sensitive
        else SyncToAsync(_run_tool_sync, thread_sensitive=True)
    )

    async def _exercise() -> tuple[bool, float, str]:
        timed_out = False
        try:
            await asyncio.wait_for(
                wrapper(SimpleNamespace(name="slow_db_tool"), {}),
                timeout=0.05,
            )
        except TimeoutError:
            timed_out = True

        started = time.monotonic()
        fast_result = await asyncio.wait_for(
            wrapper(SimpleNamespace(name="fast_db_tool"), {}),
            timeout=0.5,
        )
        elapsed = time.monotonic() - started
        return timed_out, elapsed, fast_result.content

    try:
        timed_out, elapsed, content = asyncio.run(_exercise())
        assert timed_out is True
        assert content == "fast_ok"
        assert elapsed < 0.4
    finally:
        release_slow.set()
        pool.shutdown(wait=True)
