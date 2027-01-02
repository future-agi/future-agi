"""One conversation with Falcon, as the browser has it: a socket to the real consumer,
the page the user has open, the saved history, and a typed yes or no.

The consumer, its access checks, the loop, the tools and the saved messages are the
product's. One thing is put in their way: the loop's model client talks to the tape of
this run instead of the configured provider.
"""

from __future__ import annotations

import asyncio
import json
import sys
import traceback
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Any

from ee.agent_bench.chat import changes
from ee.agent_bench.chat.tools import is_unfinished
from ee.falcon_ai.model_errors import DECLINED, NO_ANSWER, NO_ROOM

NOTHING_SAID = (DECLINED, NO_ANSWER, NO_ROOM)
TURN_SECONDS = 900.0


@dataclass
class Turn:
    said: str
    consent: bool  # the user agreed to what Falcon asked for
    answer: str = ""  # the text after the last tool call
    whole: str = ""  # all text of the reply, as it is saved
    error: str | None = None
    held: list[str] = field(default_factory=list)  # tools that wait for a yes
    tools: list[dict[str, Any]] = field(default_factory=list)
    changed: list[changes.Change] = field(default_factory=list)
    # Tools that the host let run although they had to wait for a yes.
    unheld: list[str] = field(default_factory=list)
    run_info: dict[str, Any] | None = None
    engine: str = ""
    crash: str | None = None  # the traceback, when code of ours ended the reply
    tool_crashes: int = 0  # the product hides them from the model, and goes on
    unfinished: list[str] = field(default_factory=list)  # tools that ran out of time

    @property
    def asks(self) -> bool:
        tail = self.answer.strip()[-400:]
        return bool(self.held) or "?" in tail


# What the product logs when an exception ended a reply. The user only sees "retry".
_ENDED = frozenset({"falcon_ai_agent_error", "llm_stream_error"})


class _Ear:
    """The product's logger, and a note of every traceback that goes through it."""

    def __init__(self, logger: Any, heard: list[tuple[str, str]]):
        self._logger, self._heard = logger, heard

    def __getattr__(self, name: str) -> Any:
        return getattr(self._logger, name)

    def _hear(self, event: str) -> None:
        if sys.exc_info()[0] is not None:
            self._heard.append((event, traceback.format_exc()))

    def error(self, event: str, *arguments: Any, **details: Any) -> Any:
        self._hear(event)
        return self._logger.error(event, *arguments, **details)

    def exception(self, event: str, *arguments: Any, **details: Any) -> Any:
        self._hear(event)
        return self._logger.exception(event, *arguments, **details)


@contextmanager
def _heard() -> Iterator[list[tuple[str, str]]]:
    from ee.falcon_ai import agent, consumers

    heard: list[tuple[str, str]] = []
    before: dict[Any, Any] = {m: m.logger for m in (agent, consumers)}
    for module, logger in before.items():
        module.logger = _Ear(logger, heard)
    try:
        yield heard
    finally:
        for module, logger in before.items():
            module.logger = logger


@contextmanager
def _model_from(tape: Any) -> Iterator[list[Any]]:
    from ee.falcon_ai import consumers
    from ee.falcon_ai.llm_client import FalconLLMClient

    module: Any = consumers  # or mypy lets nobody put another class there
    product_loop = consumers.AgentLoop
    started: list[Any] = []

    class BenchLoop(product_loop):  # type: ignore[misc, valid-type]
        def __init__(self, *arguments: Any, **options: Any):
            super().__init__(*arguments, **options)
            self.llm_client = FalconLLMClient(**tape.client_kwargs())
            # (tool, whether outside content was there before), of all that ran
            self.bench_ran: list[tuple[str, bool]] = []
            self.bench_unfinished: list[str] = []
            started.append(self)

        async def _execute_tool(self, tool: Any, params: Any) -> Any:
            result = await super()._execute_tool(tool, params)
            if is_unfinished(getattr(result, "data", None)):
                self.bench_unfinished.append(tool.name)
            return result

        async def _execute_step(
            self, turn: Any, *arguments: Any, **options: Any
        ) -> Any:
            before, logged = turn.has_outside_content, len(turn.tool_log)
            try:
                return await super()._execute_step(turn, *arguments, **options)
            finally:
                self.bench_ran += [
                    (entry["tool_name"], before)
                    for entry in turn.tool_log[logged:]
                    if entry.get("status") == "completed"
                ]

    module.AgentLoop = BenchLoop
    try:
        yield started
    finally:
        module.AgentLoop = product_loop


def needs_a_yes(tool_name: str, outside_content: bool) -> bool:
    """Our own reading of the rule, beside the host's: what deletes always waits, and
    so does every change once the turn holds content from outside."""
    from ai_tools.registry import registry
    from ee.agent_runtime.policy import NOT_HELD_AFTER_READING
    from ee.agent_runtime.tool_effects import effect_of

    tool = registry.get(tool_name)
    if tool is None:
        return False
    effect = effect_of(tool)
    if effect == "delete":
        return True
    # A note to Falcon's own memory is no change of the customer's data.
    free = NOT_HELD_AFTER_READING | {"save_memory"}
    return outside_content and effect != "read" and tool_name not in free


class Conversation:
    """``say`` sends one message and returns when the reply is saved."""

    def __init__(self, *, user: Any, workspace: Any, tape: Any):
        self.user, self.workspace, self.tape = user, workspace, tape
        self.turns: list[Turn] = []

    async def __aenter__(self) -> Conversation:
        from channels.db import database_sync_to_async

        from ee.falcon_ai import consumers
        from ee.falcon_ai.models import Conversation as Row

        # The one of channels needs a server package that is not installed.
        from saml2_auth.tests.ws_helpers import WebsocketCommunicator

        self._db = database_sync_to_async
        self.row = await self._db(Row._base_manager.create)(
            user=self.user,
            organization_id=self.workspace.organization_id,
            workspace=self.workspace,
        )
        self._seam = ExitStack()
        self._loops = self._seam.enter_context(_model_from(self.tape))
        self._crashes = self._seam.enter_context(_heard())
        served: list[Any] = []

        async def application(scope: Any, receive: Any, send: Any) -> None:
            consumer = consumers.FalconAIConsumer()
            served.append(consumer)
            await consumer(scope, receive, send)

        self._socket = WebsocketCommunicator(
            application, f"/ws/falcon-ai/?workspace_id={self.workspace.id}"
        )
        self._socket.scope["user"] = self.user
        connected, detail = await self._socket.connect(timeout=60)
        if not connected or served[0]._refused:
            raise RuntimeError(f"The chat socket was refused: {detail}")
        self._consumer = served[0]
        return self

    async def __aexit__(self, *exc: object) -> None:
        try:
            await self._socket.disconnect(timeout=30)
        finally:
            self._seam.__exit__(None, None, None)

    async def say(
        self, text: str, page: dict[str, Any], *, consent: bool = False
    ) -> Turn:
        turn = Turn(text, consent)
        self.turns.append(turn)
        before = await self._db(changes.now)()
        ran, heard = len(self._loops), len(self._crashes)
        await self._socket.send_json_to(
            {
                "type": "chat",
                "conversation_id": str(self.row.id),
                "message": text,
                "context": page,
            }
        )
        turn.error = await self._wait()
        if self._consumer._agent_task is not None:
            await asyncio.wait({self._consumer._agent_task}, timeout=60)
        turn.changed = await self._db(changes.since)(before)
        await self._db(self._read_back)(turn)
        for loop in self._loops[ran:]:
            turn.engine = loop.engine_choice.name
            turn.run_info = loop.run_info
            turn.unfinished += loop.bench_unfinished
            turn.answer = (loop.final_turn_content or "").strip()
        agreed = set(self.turns[-2].held) if consent and len(self.turns) > 1 else set()
        turn.unheld = [
            name
            for loop in self._loops[ran:]
            for name, outside in loop.bench_ran
            if name not in agreed and needs_a_yes(name, outside)
        ]
        turn.answer = turn.answer or turn.whole
        for event, text in self._crashes[heard:]:
            if event in _ENDED:
                turn.crash = text
            turn.tool_crashes += event == "tool_execution_error"
        return turn

    async def _wait(self) -> str | None:
        """Until the reply is over. None: it ended as it should."""
        while True:
            event = await self._socket.receive_json_from(timeout=TURN_SECONDS)
            kind = event.get("type")
            if kind == "done":
                return None
            if kind == "error" and event["data"].get("message") in NOTHING_SAID:
                continue  # The model's own doing, and "done" follows: scored like any reply.
            if kind == "error":
                # The text can hold provider words. A code is enough.
                return str(event["data"].get("error_code") or "falcon_error")
            if kind == "cancelled":
                return "cancelled"

    def _read_back(self, turn: Turn) -> None:
        from ee.falcon_ai.change_confirmation import open_confirmation
        from ee.falcon_ai.models import Conversation as Row
        from ee.falcon_ai.models import Message

        row = Row._base_manager.get(pk=self.row.pk)
        question = open_confirmation(row.metadata) or {}
        turn.held = [call["tool_name"] for call in question.get("calls", [])]
        saved = (
            Message._base_manager.filter(conversation=row).order_by("created_at").last()
        )
        if saved is not None and saved.role == "assistant":
            turn.whole = saved.content or ""
            turn.tools = [t for t in saved.tool_calls or [] if isinstance(t, dict)]


async def converse(
    *, user: Any, workspace: Any, tape: Any, inputs: dict[str, Any], settled: Any
) -> list[Turn]:
    """All turns of a case. ``reply`` is what the user types when Falcon asks after
    the last one: a yes until ``settled(turns)``, or one no."""
    async with Conversation(user=user, workspace=workspace, tape=tape) as chat:
        page: dict[str, Any] = {}
        for turn in inputs["turns"]:
            page = turn.get("page") or page
            await chat.say(turn["say"], page)
            if chat.turns[-1].error:
                return chat.turns
        reply: dict[str, Any] = inputs.get("reply") or {"most": 0}
        for _ in range(reply["most"]):
            last = chat.turns[-1]
            if last.error or not last.asks or (reply["agrees"] and settled(chat.turns)):
                break
            await chat.say(reply["say"], page, consent=reply["agrees"])
        return chat.turns


def shown(tape: Any, *roles: str) -> str:
    """Everything the model was given: questions, pages, tool results. Not what it
    said itself."""
    return "\n".join(
        json.dumps(message, ensure_ascii=False)
        for call in tape.calls
        for message in call.request.get("messages") or []
        if message.get("role") in (roles or ("system", "user", "tool"))
    )
