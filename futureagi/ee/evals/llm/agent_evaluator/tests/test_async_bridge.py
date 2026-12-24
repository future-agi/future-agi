"""Unit tests for AgentEvaluator's asgiref async-to-sync bridge."""

import asyncio
import contextvars
import inspect
import threading
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async

from ee.evals.llm.agent_evaluator.evaluator import (
    AgentEvaluator,
    _run_async_bridge,
)


def test_bridge_runs_on_dedicated_non_daemon_thread_in_sync_context():
    marker: contextvars.ContextVar[str] = contextvars.ContextVar(
        "sync_marker", default="unset"
    )
    caller_tid = threading.get_ident()
    observed: dict[str, object] = {}
    bridge_threads: list[tuple[str, bool]] = []

    async def _sample() -> str:
        observed["tid"] = threading.get_ident()
        observed["marker"] = marker.get()
        return "ok-sync"

    def _record_close() -> None:
        current = threading.current_thread()
        bridge_threads.append((current.name, current.daemon))

    token = marker.set("sync-propagated")
    try:
        with patch("django.db.close_old_connections", side_effect=_record_close):
            assert _run_async_bridge(_sample) == "ok-sync"
    finally:
        marker.reset(token)

    assert observed["tid"] != caller_tid
    assert observed["marker"] == "sync-propagated"
    assert bridge_threads == [
        ("agent-eval-async-bridge", False),
        ("agent-eval-async-bridge", False),
    ]


def test_bridge_isolates_when_event_loop_is_already_running():
    marker: contextvars.ContextVar[str] = contextvars.ContextVar(
        "marker", default="unset"
    )
    caller_tid = threading.get_ident()
    observed: dict[str, object] = {}
    close_threads: list[str] = []

    async def _inner() -> str:
        observed["tid"] = threading.get_ident()
        observed["marker"] = marker.get()
        return "ok-running-loop"

    async def _outer() -> str:
        token = marker.set("propagated")
        try:
            return _run_async_bridge(_inner)
        finally:
            marker.reset(token)

    with patch(
        "django.db.close_old_connections",
        side_effect=lambda: close_threads.append(threading.current_thread().name),
    ):
        assert asyncio.run(_outer()) == "ok-running-loop"

    assert observed["tid"] != caller_tid
    assert observed["marker"] == "propagated"
    assert close_threads == ["agent-eval-async-bridge", "agent-eval-async-bridge"]


def test_bridge_isolates_from_outer_loop_under_sync_to_async():
    observed: dict[str, object] = {}
    close_threads: list[str] = []

    async def _inner() -> str:
        observed["loop"] = asyncio.get_running_loop()
        observed["tid"] = threading.get_ident()
        return "ok-sync-to-async"

    async def _outer() -> tuple[asyncio.AbstractEventLoop, int, str]:
        outer_loop = asyncio.get_running_loop()
        outer_tid = threading.get_ident()
        result = await sync_to_async(_run_async_bridge, thread_sensitive=False)(_inner)
        return outer_loop, outer_tid, result

    with patch(
        "django.db.close_old_connections",
        side_effect=lambda: close_threads.append(threading.current_thread().name),
    ):
        outer_loop, outer_tid, result = asyncio.run(_outer())

    assert result == "ok-sync-to-async"
    assert observed["loop"] is not outer_loop
    assert observed["tid"] != outer_tid
    assert close_threads == ["agent-eval-async-bridge", "agent-eval-async-bridge"]


def test_bridge_propagates_timeout_and_cancels_inner_coroutine():
    cancelled_runs: list[str] = []

    def _make_slow(label: str):
        async def _slow() -> None:
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled_runs.append(label)
                raise

        async def _with_timeout() -> None:
            await asyncio.wait_for(_slow(), timeout=0.02)

        return _with_timeout

    with patch("django.db.close_old_connections"):
        with pytest.raises(TimeoutError):
            _run_async_bridge(_make_slow("sync"))

        async def _outer() -> None:
            with pytest.raises(TimeoutError):
                _run_async_bridge(_make_slow("running-loop"))

        asyncio.run(_outer())

    assert cancelled_runs == ["sync", "running-loop"]


def test_bridge_propagates_exceptions_from_both_contexts():
    class _BoomError(RuntimeError):
        pass

    async def _boom() -> None:
        raise _BoomError("failed")

    with patch("django.db.close_old_connections"):
        with pytest.raises(_BoomError, match="failed"):
            _run_async_bridge(_boom)

        async def _outer() -> None:
            with pytest.raises(_BoomError, match="failed"):
                _run_async_bridge(_boom)

        asyncio.run(_outer())


def test_run_agent_uses_asgiref_bridge_not_thread_pool_executor():
    source = inspect.getsource(AgentEvaluator._run_agent)
    assert "_run_async_bridge(" in source
    assert "ThreadPoolExecutor" not in source
