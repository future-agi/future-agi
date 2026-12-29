"""Closing the eval client's stream closes the parent stream at once.

Left open, the parent stream is closed later by the event loop's
async-generator finalizer, in another task and context than the one that
opened it, and a context variable it set can no longer be reset there (as
when a tracing span fails to detach its context).
"""

import asyncio
import contextvars
from contextlib import aclosing
from types import SimpleNamespace

import pytest

from ee.evals.llm.agent_evaluator.context.client import EvalLLMClient
from ee.falcon_ai.llm_client import FalconLLMClient

CHUNK = {"choices": [{"delta": {"content": "A"}}]}

_opened_in = contextvars.ContextVar("test_stream_opened_in", default=None)


@pytest.fixture
def parent(monkeypatch):
    """The parent client's stream: sets a context variable when it opens and
    resets it when it closes, recording any failure to reset."""
    state = SimpleNamespace(closed=False, errors=[], stall=False, waiting=None)

    async def stream_completion(self, messages, tools=None):
        token = _opened_in.set("stream")
        try:
            yield CHUNK
            if state.stall:
                state.waiting.set()
                await asyncio.Event().wait()
            yield CHUNK
        finally:
            state.closed = True
            try:
                _opened_in.reset(token)
            except ValueError as exc:
                state.errors.append(exc)

    monkeypatch.setattr(FalconLLMClient, "stream_completion", stream_completion)
    return state


def _client():
    return EvalLLMClient(
        provider="turing", model="turing_large", max_tokens=1024, temperature=0.0
    )


def test_closing_the_eval_stream_closes_the_parent_stream_in_its_context(parent):
    loop_errors = []

    async def run():
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, ctx: loop_errors.append(ctx)
        )
        async with aclosing(_client().stream_completion([])) as stream:
            assert await anext(stream) == CHUNK
        # Closed by now, not on a later turn of the loop.
        closed = parent.closed
        await asyncio.sleep(0)
        return closed

    closed = asyncio.run(run())
    assert closed
    assert parent.errors == []
    assert loop_errors == []


def test_cancelling_the_consumer_closes_the_parent_stream(parent):
    parent.stall = True

    async def run():
        parent.waiting = asyncio.Event()

        async def consume():
            async with aclosing(_client().stream_completion([])) as stream:
                async for _ in stream:
                    pass

        task = asyncio.create_task(consume())
        await asyncio.wait_for(parent.waiting.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return parent.closed

    assert asyncio.run(run())
    assert parent.errors == []
