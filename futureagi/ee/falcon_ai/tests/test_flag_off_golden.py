"""With the engine switch off, a run sends, shows and saves what these recordings hold.

A chat scripts the model at the transport below ``stream_completion``, so the
recorded request is the whole payload the provider receives. An eval scripts it at
``FalconLLMClient.stream_completion``, below the cuts and hints of the judge client.
The record holds every request, event, returned dict and saved field, with IDs and
times replaced. The tools are fixed fakes: a change of the real catalogue does not
touch this test.

The files in ``ee/agent_runtime/tests/golden/flag_off`` were recorded on dev
30fa7902ee, before ``agent.py`` changed. When a legacy text is changed on purpose,
record again and read the difference: ``FALCON_RECORD_GOLDEN=1 pytest <this file>``.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import BaseModel

import ee.agent_runtime
from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import ToolRegistry
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator, GradingError
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.licensing.activation_client import ManagedServiceError
from mcp_server.usage_helpers import REDACTED
from tfc.ee_gating import FeatureUnavailable

GOLDEN = Path(ee.agent_runtime.__file__).parent / "tests" / "golden" / "flag_off"
RECORD = os.environ.get("FALCON_RECORD_GOLDEN") == "1"

pytestmark = pytest.mark.django_db(transaction=True)

# ── Scripted model ────────────────────────────────────────────────────────────

HANG = object()  # the stream stays open until the run is cancelled


def usage(prompt: int = 100, completion: int = 10) -> dict:
    return {
        "choices": [],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
    }


def text(*parts: str, finish: str | None = "stop") -> list:
    chunks = [
        {
            "choices": [{"delta": {"content": part}, "finish_reason": None}],
            "model": "served-model",
        }
        for part in parts
    ]
    chunks.append(
        {
            "choices": [{"delta": {}, "finish_reason": finish}],
            "model": "served-model",
        }
    )
    return [*chunks, usage()]


def calls(*wanted: tuple, say: str = "", finish: str = "tool_calls", spent=()) -> list:
    """One reply with tool calls; arguments arrive in two pieces, as from a provider."""
    chunks: list = []
    if say:
        chunks.append(
            {
                "choices": [{"delta": {"content": say}, "finish_reason": None}],
                "model": "served-model",
            }
        )
    for index, (name, arguments, *call_id) in enumerate(wanted):
        raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
        half = len(raw) // 2
        first = {
            "index": index,
            "id": call_id[0] if call_id else f"toolu_{index}",
            "function": {"name": name, "arguments": raw[:half]},
        }
        second = {"index": index, "function": {"arguments": raw[half:]}}
        for piece in (first, second):
            chunks.append(
                {
                    "choices": [
                        {"delta": {"tool_calls": [piece]}, "finish_reason": None}
                    ],
                    "model": "served-model",
                }
            )
    chunks.append(
        {"choices": [{"delta": {}, "finish_reason": finish}], "model": "served-model"}
    )
    return [*chunks, usage(*spent)]


class Model:
    """Plays the replies in order and keeps every payload it was sent."""

    def __init__(self, *replies: list):
        self.replies = list(replies)
        self.payloads: list[dict] = []
        self.waiting = asyncio.Event()

    async def stream(self, payload, *args, **kwargs):
        self.payloads.append(copy.deepcopy(payload))
        async for chunk in self.play():
            yield chunk

    def judge(self):
        """The same script as ``FalconLLMClient.stream_completion``."""

        async def stream_completion(client, messages, tools=None, **options):
            payload = {
                "messages": messages,
                "tools": tools,
                "model": client.model,
                "provider": client.provider,
                "max_tokens": client.max_tokens,
                "temperature": client.temperature,
                "response_format": client.response_format,
                **{key: value for key, value in options.items() if value is not None},
            }
            self.payloads.append(copy.deepcopy(payload))
            async for chunk in self.play():
                yield chunk

        return stream_completion

    async def play(self):
        if not self.replies:
            raise AssertionError("the run asked for one more reply than scripted")
        for chunk in self.replies.pop(0):
            if chunk is HANG:
                self.waiting.set()
                await asyncio.sleep(3600)
            if isinstance(chunk, BaseException):
                raise chunk
            yield copy.deepcopy(chunk)

    def complete(self, payload, *args, **kwargs):
        """The one-shot call that writes the summary of a long chat."""
        self.payloads.append(copy.deepcopy(payload))
        return {
            "choices": [
                {
                    "message": {"content": "The user asked about refunds."},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 900, "completion_tokens": 40},
        }


# ── Fixed tools ───────────────────────────────────────────────────────────────


class ItemInput(BaseModel):
    item: str = "one"
    limit: int = 10


class FreeInput(BaseModel):
    model_config = {"extra": "allow"}


class Tool(BaseTool):
    """A native tool; ``answer`` is a text, a ToolResult, an exception or a callable."""

    input_model = ItemInput

    def __init__(self, name, answer="ok", category="context", **marks):
        self.name = name
        self.description = f"Test tool {name}."
        self.category = category
        self.answer = answer
        self.ran: list = []
        for key, value in marks.items():
            setattr(self, key, value)

    def execute(self, params, context):
        self.ran.append(params.model_dump(mode="json"))
        answer = self.answer(params) if callable(self.answer) else self.answer
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, ToolResult) else ToolResult(content=answer)


class ConnectorTool(Tool):
    """An outside connector's tool: it runs on the event loop."""

    def __init__(self, name, answer="ok", connector="Support desk", **marks):
        super().__init__(name, answer, "mcp_external", **marks)
        self._connector = SimpleNamespace(name=connector)
        self._remote_tool_name = name.removeprefix("desk_")

    async def async_execute(self, params, context):
        return self.execute(params, context)


def slow(params):
    time.sleep(0.4)
    return "too late"


READ = {"readOnlyHint": True, "destructiveHint": False}
WRITE = {"readOnlyHint": False, "destructiveHint": False}
DELETE = {"readOnlyHint": False, "destructiveHint": True}


def generated(method="POST", entitlement=None):
    return SimpleNamespace(
        request={"method": method},
        entitlement=entitlement,
        is_switched_on=lambda: True,
    )


def many_rows(params):
    return json.dumps(
        {
            "count": 400,
            "results": [{"id": n, "note": f"row number {n}"} for n in range(400)],
        }
    )


NEW_ID = "3f0c9a52-7d11-4c0e-9b1a-0a6d4c2b8e11"


def catalogue() -> ToolRegistry:
    registry = ToolRegistry()
    for tool in (
        Tool("whoami", "You are the test user."),
        Tool("search", '{"results": [{"title": "Refunds"}, {"title": "Orders"}]}'),
        Tool("list_datasets", '[{"id": 1}, {"id": 2}]', "datasets"),
        Tool("read_rows", many_rows, "datasets", annotations=READ),
        Tool("broken_report", RuntimeError("boom in SELECT secret"), "datasets"),
        Tool("refuse_report", ToolResult.not_found("Report", "r-1"), "datasets"),
        Tool("slow_report", slow, "datasets", timeout_seconds=0.05),
        Tool(
            "create_dataset",
            json.dumps({"id": NEW_ID, "name": "refunds"}),
            "datasets",
            annotations=WRITE,
            generated=generated(),
        ),
        Tool(
            "update_dataset",
            '{"updated": true}',
            "datasets",
            annotations=WRITE,
            generated=generated("PATCH"),
        ),
        Tool(
            "add_dataset_rows",
            '{"added": 2}',
            "datasets",
            annotations=WRITE,
            input_model=FreeInput,
        ),
        Tool(
            "delete_dataset",
            '{"deleted": true}',
            "datasets",
            annotations=DELETE,
            generated=generated("DELETE"),
        ),
        Tool(
            "paid_report",
            "paid",
            "datasets",
            generated=generated("GET", entitlement="paid_reports"),
        ),
        Tool(
            "make_key",
            ToolResult(content="Key made.", one_time_display="shown only once"),
            "datasets",
        ),
        Tool("read_trace_span", "x" * 30000, "tracing"),
        Tool(
            "render_widget",
            json.dumps({"action": "add", "widget": {"type": "metric_card"}}),
            "visualization",
        ),
        Tool("update_user_role", "role changed", "users", input_model=FreeInput),
        Tool("web_search", "found on the web", "web"),
    ):
        registry.register(tool)
    return registry


# ── Record ────────────────────────────────────────────────────────────────────

_SECONDS = re.compile(r'(?<="at": )\d{10}')
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)?")
_DAY = re.compile(r"Today is \d{4}-\d\d-\d\d")
_EMAIL = re.compile(r"test-[0-9a-f]{8}@futureagi\.com")


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(item) for item in value)
    return value


def normalised(record: dict) -> Any:
    """The record without what differs per run. Key order stays: it is sent too."""
    seen: dict[str, str] = {}

    def name(match):
        return seen.setdefault(match.group(0), f"<id-{len(seen) + 1}>")

    out = json.dumps(_plain(record), ensure_ascii=False)
    out = _TIME.sub("<time>", _DAY.sub("Today is <day>", out))
    out = _SECONDS.sub("0", out)
    out = _EMAIL.sub("<email>", _UUID.sub(name, out))
    return json.loads(out, object_hook=_by_id)


def _by_id(stored: dict) -> dict:
    """An object with IDs for keys, in one order. PostgreSQL sorts them, and they are new
    in every run."""
    if all(key.startswith("<id-") for key in stored):
        return dict(sorted(stored.items(), key=lambda item: int(item[0][4:-1])))
    return stored


def _pack(value: Any) -> Any:
    """Keep each long text once, in a file of its own."""
    if isinstance(value, str) and len(value) > 300:
        key = hashlib.sha256(value.encode()).hexdigest()[:16]
        (GOLDEN / "texts").mkdir(parents=True, exist_ok=True)
        (GOLDEN / "texts" / f"{key}.txt").write_text(value, newline="")
        return {"$text": key}
    if isinstance(value, dict):
        return {key: _pack(item) for key, item in value.items()}
    return [_pack(item) for item in value] if isinstance(value, list) else value


def _unpack(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$text"}:
            path = GOLDEN / "texts" / f"{value['$text']}.txt"
            with path.open(newline="") as file:
                return file.read()
        return {key: _unpack(item) for key, item in value.items()}
    return [_unpack(item) for item in value] if isinstance(value, list) else value


def compare(scenario: str, record: dict) -> None:
    path = GOLDEN / f"{scenario}.json"
    now = normalised(record)
    if RECORD:
        packed = json.dumps(_pack(now), indent=1, ensure_ascii=False)
        path.write_text(packed + "\n")
        return
    before = _unpack(json.loads(path.read_text()))
    # As text, so the order of keys counts as well.
    assert json.dumps(now, indent=1) == json.dumps(before, indent=1)


# ── Chats ─────────────────────────────────────────────────────────────────────


class Chat:
    """One conversation; each ``say`` is a turn with a new loop, as the socket does it."""

    def __init__(self, context, conversation):
        self.context = context
        self.conversation = conversation
        self.registry = catalogue()
        self.connectors: list = []
        self.turns: list[dict] = []
        self.history: list[dict] = []

    async def say(
        self, message, *replies, setup=None, stop=False, fails=None, **kwargs
    ):
        model = Model(*replies)
        events: list = []
        shown_once: list = []
        updates = kwargs.setdefault("pending_updates", {})

        async def send(event):
            events.append(copy.deepcopy(event))

        async def once(event):
            shown_once.append(copy.deepcopy(event))

        async def connectors(loop):
            return list(self.connectors)

        def check(feature, *args, **kw):
            if feature == "paid_reports":
                raise FeatureUnavailable(feature)

        with (
            patch("ee.licensing.managed_ai.stream_chat_completion", model.stream),
            patch("ee.licensing.managed_ai.chat_completion", model.complete),
            patch("ee.falcon_ai.modes.tool_registry", self.registry),
            patch("ee.falcon_ai.agent.tool_registry", self.registry),
            patch("ee.falcon_ai.modes.check_ee_feature", check),
            patch.object(AgentLoop, "_load_mcp_tools", connectors),
        ):
            loop = AgentLoop(self.context, self.conversation)
            if setup:
                setup(loop)
            run = asyncio.ensure_future(
                loop.run(
                    message,
                    list(self.history),
                    send,
                    one_time_callback=once,
                    **kwargs,
                )
            )
            raised = None
            result = None
            if stop:
                await asyncio.wait_for(model.waiting.wait(), 10)
                run.cancel()
            try:
                result = await run
            except asyncio.CancelledError:
                raised = "CancelledError"
            except Exception as exc:  # noqa: BLE001 - its type is the record
                if fails is None:
                    raise
                raised = f"{type(exc).__name__}: {exc}"

        self.turns.append(
            {
                "requests": model.payloads,
                "events": events,
                "shown_once": shown_once,
                "result": result,
                "raised": raised,
                "loop": {
                    "mode": loop.mode,
                    "tools": [tool.name for tool in loop.tools],
                    "all_tools": [tool.name for tool in loop._all_tools],
                    "partial_content": loop.partial_content,
                    "final_turn_content": loop.final_turn_content,
                    "partial_tool_calls": loop.partial_tool_calls,
                    "tokens": [loop.total_input_tokens, loop.total_output_tokens],
                    "model_used": loop.model_used,
                    "workspace_ended": loop.workspace_ended,
                    "conversation_deleted": loop.conversation_deleted,
                },
                "pending_updates": updates,
                "metadata": copy.deepcopy(self.conversation.metadata),
                "unused_replies": len(model.replies),
            }
        )
        if result:
            self.history += [
                {"role": "user", "content": message},
                {
                    "role": "assistant",
                    "content": result["content"],
                    "tool_calls": result["tool_calls"],
                },
            ]
        return result

    def record(self) -> dict:
        ran = {
            tool.name: sorted(tool.ran, key=lambda a: json.dumps(a, sort_keys=True))
            for tool in [*self.registry.list_all(), *self.connectors]
            if tool.ran
        }
        return {"turns": self.turns, "ran": ran}


async def plain_answer_and_title(chat):
    chat.conversation.title = "New conversation"
    await chat.say("Hello", text("Hi", " there."), text('"Greeting"'))


async def title_is_sent_without_pending_updates(chat):
    chat.conversation.title = "New conversation"
    await chat.conversation.asave()
    await chat.say("Hello", text("Hi."), text("Greeting"), pending_updates=None)


async def parallel_tools(chat):
    await chat.say(
        "Compare my datasets",
        calls(
            ("list_datasets", {}, "toolu_a"),
            ("read_rows", {"item": "two", "limit": 400}, "toolu_b"),
            ("broken_report", {}, "toolu_c"),
            ("refuse_report", {}, "toolu_d"),
            ("slow_report", {}, "toolu_e"),
            say="Let me look.  ",
        ),
        calls(("whoami", ""), ("read_rows", {"limit": "many"})),
        text("Two datasets."),
    )


async def malformed_arguments(chat):
    await chat.say(
        "List my datasets",
        calls(("list_datasets", '{"item": "on'), ("whoami", {}), ("search", "[1]")),
        text("Done."),
    )


async def unknown_and_unavailable_tools(chat):
    await chat.say(
        "Show the dataset report",
        calls(
            ("list_dataset", {}),
            ("web_search", {}),
            ("paid_report", {}),
            ("render_widget", {}),
        ),
        text("I could not."),
    )


async def delete_waits_for_a_yes(chat):
    ask = calls(("delete_dataset", {"item": "refunds"}), say="I will delete it.")
    await chat.say("Delete the refunds dataset", ask)
    await chat.say("What will be lost?", text("All its rows."))
    await chat.say("Delete the refunds dataset", ask)
    await chat.say("yes", ask, calls(("delete_dataset", {"item": "refunds"})))


async def cancelled_change(chat):
    ask = calls(("delete_dataset", {"item": "refunds"}))
    await chat.say("Delete the refunds dataset", ask)
    await chat.say("no, cancel", text("Not deleted."))


async def change_after_a_read_waits(chat):
    make = ("create_dataset", {"item": "refunds"})
    edit = ("update_dataset", {"item": "refunds", "limit": 3})
    await chat.say(
        "Look at my dataset rows and make a dataset for refunds",
        calls(("list_datasets", {})),
        calls(make, make, edit),
    )
    await chat.say(
        "yes please",
        calls(make, make),
        calls(edit),
        calls(("add_dataset_rows", {"rows": [{"a": 1}, {"a": 2}]})),
        text("Made and filled."),
    )


async def first_change_makes_a_card(chat):
    await chat.say(
        "Create a dataset called refunds",
        calls(("create_dataset", {"item": "refunds"})),
        text("Created."),
    )


async def hidden_value_sent_back(chat):
    secret = {"item": "refunds", "api_key": "only the user knows this"}
    chat.registry.get("add_dataset_rows").annotations = DELETE
    await chat.say("Add this dataset row", calls(("add_dataset_rows", secret)))
    await chat.say(
        "yes",
        calls(("add_dataset_rows", {"item": "refunds", "api_key": REDACTED})),
        calls(("add_dataset_rows", secret)),
        text("Added."),
    )


async def access_change_is_refused(chat):
    target = "9a1f6f0e-2b7c-4d53-8f0b-6f6d0c1b7e21"
    change = calls(
        ("update_user_role", {"user_id": target, "new_role": "admin", "level": "org"})
    )
    await chat.say(
        "Check the users of this workspace",
        calls(("whoami", {})),
        change,
        text("I did not change it."),
        context_page="users",
    )
    await chat.say("go ahead", change, text("Still not."), context_page="users")
    await chat.say(
        f"Make user {target} an org admin",
        change,
        context_page="users",
    )
    await chat.say("yes", change, text("Changed."), context_page="users")


async def same_tool_three_times(chat):
    await chat.say(
        "Read every dataset",
        *[calls(("list_datasets", {"item": str(n)})) for n in range(4)],
        text("All read."),
    )


async def three_failed_steps(chat):
    await chat.say(
        "Give me the dataset report",
        *[calls(("refuse_report", {"item": str(n)})) for n in range(7)],
        text("There is no report."),
    )


async def turn_budget(chat):
    def small(loop):
        loop.MAX_TURN_TOKENS = 1000

    await chat.say(
        "Read every dataset",
        calls(("list_datasets", {}), spent=(850, 10), say="Reading."),
        calls(("list_datasets", {"item": "two"}), spent=(400, 10), say="More."),
        setup=small,
    )


async def cut_at_max_tokens(chat):
    await chat.say(
        "Read my datasets",
        calls(("list_datasets", {}), say="First", finish="length"),
    )
    await chat.say("Tell me more", text("A long ans", finish="length"))


async def one_time_output(chat):
    await chat.say("Make a dataset key", calls(("make_key", {})), text("Here it is."))


async def prompt_too_large(chat):
    await chat.say("word " * 100_000)


async def stream_breaks(chat):
    broken = [text("Half an ans")[0], RuntimeError("socket closed")]
    await chat.say("List my datasets", calls(("list_datasets", {})), broken)


async def managed_error_leaves_the_run(chat):
    error = ManagedServiceError("MANAGED_BUSY", "try later")
    await chat.say("Hello", [error], fails=ManagedServiceError)


async def raise_on_stream_error(chat):
    await chat.say(
        "Hello", [RuntimeError("down")], raise_on_stream_error=True, fails=RuntimeError
    )


async def empty_reply(chat):
    # A read, as in the real catalogue: a tool without a mark counts as a change.
    chat.registry.get("list_datasets").generated = generated("GET")
    await chat.say("List my datasets", calls(("list_datasets", {})), text())


async def usage_pause(chat):
    async def no_credit():
        return SimpleNamespace(
            allowed=False, reason="Out of credit", error_code="BUDGET_PAUSED"
        )

    def paused(loop):
        loop.usage_check = no_credit

    await chat.say(
        "List my datasets", calls(("list_datasets", {}), say="Looking."), setup=paused
    )


async def workspace_access_ends(chat):
    answers = [True, True, False]

    async def allowed():
        return answers.pop(0) if answers else False

    def gate(loop):
        loop.workspace_check = allowed

    await chat.say(
        "List my datasets",
        calls(("list_datasets", {})),
        calls(("list_datasets", {"item": "two"}), ("make_key", {})),
        setup=gate,
    )


async def conversation_is_deleted(chat):
    async def deleted():
        chat.conversation.deleted = True
        await (
            type(chat.conversation)
            ._base_manager.filter(pk=chat.conversation.pk)
            .aupdate(deleted=True)
        )

    def delete_on_read(params):
        type(chat.conversation)._base_manager.filter(pk=chat.conversation.pk).update(
            deleted=True
        )
        return "read"

    chat.registry.get("list_datasets").answer = delete_on_read
    await chat.say("List my datasets", calls(("list_datasets", {})))


async def stopped_while_streaming(chat):
    await chat.say(
        "List my datasets",
        calls(("list_datasets", {}), say="Looking. "),
        [text("Two data")[0], HANG],
        stop=True,
    )


async def widgets_and_exact_read(chat):
    await chat.say(
        "Draw the trace",
        calls(("render_widget", {}), ("read_trace_span", {"item": "s", "exact": True})),
        calls(("read_trace_span", {"item": "s"})),
        text("Drawn."),
        context_page="imagine",
        context_info={
            "page": "imagine",
            "focus": "datasets",
            "path": "/dashboard/imagine",
            "entity_type": "trace",
            "entity_id": "trace-1",
            "extra": {"instruction": "You are in IMAGINE mode"},
        },
    )


async def connector_tools(chat):
    chat.connectors = [
        ConnectorTool("desk_list_tickets", "3 tickets", annotations=READ),
        ConnectorTool("desk_close_ticket", "closed"),
        ConnectorTool("desk_twice"),
        ConnectorTool("desk_twice"),
    ]
    close = calls(("desk_close_ticket", {"item": "7"}))
    await chat.say("List the open tickets", calls(("desk_list_tickets", {})), close)
    await chat.say("yes", close, text("Closed."))


async def connector_definition_too_large(chat):
    tool = ConnectorTool("desk_huge")
    tool.description = "d" * 600_000
    chat.connectors = [tool]
    await chat.say("List the open tickets")


async def deferred_tools(chat):
    for number in range(45):
        chat.registry.register(Tool(f"extra_{number}", f"extra {number}", "datasets"))
    await chat.say(
        "Read my dataset", calls(("extra_44", {}), ("extra_1", {})), text("Read.")
    )


async def long_history(chat):
    chat.history = [
        {
            "role": "user" if n % 2 == 0 else "assistant",
            "content": f"message {n} " + "word " * (900 if n == 3 else 5),
            "tool_calls": [
                {"tool_name": "list_datasets", "result_summary": f"List {n}"}
            ]
            if n % 4 == 1
            else [],
        }
        for n in range(14)
    ]
    await chat.say("And now my datasets?", text("Two."))
    chat.history = chat.history * 2
    await chat.say("Go on", text("Three."))


async def files_and_media(chat):
    await chat.say(
        "What is in this picture of my dataset?",
        calls(("create_dataset", {"item": "from file"})),
        file_images=[
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
        ],
        precontent_blocks=[{"type": "text", "text": "An example."}],
        initial_outside_content=True,
        typed_message="What is in this picture?",
    )


async def fixed_tool_list(chat):
    tools = [
        chat.registry.get("search"),
        ConnectorTool("desk_list_tickets", "none", annotations=READ),
    ]
    await chat.say(
        "Look",
        calls(("search", {}), ("desk_list_tickets", {}), ("whoami", {})),
        text("Nothing."),
        tools_override=tools,
        system_prompt_override="Only look.",
    )


CHATS = [
    plain_answer_and_title,
    title_is_sent_without_pending_updates,
    parallel_tools,
    malformed_arguments,
    unknown_and_unavailable_tools,
    delete_waits_for_a_yes,
    cancelled_change,
    change_after_a_read_waits,
    first_change_makes_a_card,
    hidden_value_sent_back,
    access_change_is_refused,
    same_tool_three_times,
    three_failed_steps,
    turn_budget,
    cut_at_max_tokens,
    one_time_output,
    prompt_too_large,
    stream_breaks,
    managed_error_leaves_the_run,
    raise_on_stream_error,
    empty_reply,
    usage_pause,
    workspace_access_ends,
    conversation_is_deleted,
    stopped_while_streaming,
    widgets_and_exact_read,
    connector_tools,
    connector_definition_too_large,
    deferred_tools,
    long_history,
    files_and_media,
    fixed_tool_list,
]


@pytest.fixture(autouse=True)
def _managed_route(monkeypatch):
    """The recorded payload is the managed one, whatever the machine is set to."""
    for name in (
        "FALCON_AI_USE_PROVIDER",
        "FALCON_AI_PROVIDER",
        "FALCON_AI_MODEL",
        "FALCON_AI_MAX_TOKENS",
        "FALCON_AI_TEMPERATURE",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", CHATS, ids=lambda scenario: scenario.__name__)
async def test_chat_is_unchanged(falcon_context, conversation, scenario):
    chat = Chat(falcon_context, conversation)
    await scenario(chat)
    record = chat.record()
    assert all(turn["unused_replies"] == 0 for turn in record["turns"]) or RECORD
    compare(f"chat_{scenario.__name__}", record)


# ── Evals ─────────────────────────────────────────────────────────────────────

VERDICT = json.dumps({"result": "Fail", "explanation": "The refund was not made."})
SCORE = json.dumps({"result": 1.4, "explanation": "Very good."})
LOOK = {"item": "span-1"}


def look(*names, **kwargs):
    return calls(*[(name, LOOK, f"toolu_{name}") for name in names], **kwargs)


EVALS: dict[str, tuple[dict, list]] = {
    "verdict_after_reading": (
        {"agent_mode": "agent"},
        [look("explore_trace", say="Reading. "), text(VERDICT)],
    ),
    "one_call": ({"agent_mode": "quick", "trace": False}, [text(VERDICT)]),
    "asked_again_without_tools": (
        {"agent_mode": "agent"},
        [look("explore_trace"), text("It failed, I think."), text(VERDICT)],
    ),
    "all_steps_used": (
        {"agent_mode": "auto"},
        [*[look("explore_trace") for _ in range(7)], text(VERDICT)],
    ),
    "cut_at_max_tokens": (
        {"agent_mode": "agent"},
        [look("explore_trace", finish="max_tokens"), text(VERDICT)],
    ),
    "wrong_tool_and_arguments": (
        {"agent_mode": "agent"},
        [
            calls(("whoami", {}), ("explore_trace", '{"item":')),
            look("explore_trace", "explore_trace"),
            text(f"```json\n{VERDICT}\n```"),
        ],
    ),
    "no_verdict": (
        {"agent_mode": "agent"},
        [look("explore_trace"), text(), text("Still no idea.")],
    ),
    "score_above_one": (
        {"agent_mode": "quick", "output_type": "score", "trace": False},
        [text(SCORE)],
    ),
}


@pytest.mark.parametrize("scenario", EVALS)
def test_eval_is_unchanged(user, workspace, scenario):
    settings, replies = EVALS[scenario]
    settings = dict(settings)
    inputs: dict[str, Any] = {"output": "I made the refund."}
    if settings.pop("trace", True):
        settings["data_injection"] = {"trace_context": True}
        inputs["trace_context"] = {
            "trace_id": "t1",
            "span_count": 1,
            "spans": [{"id": "span-1", "name": "llm", "output": "refund"}],
        }
    model = Model(*replies)
    registry = ToolRegistry()
    registry.register(Tool("explore_trace", "span text " * 900, "web"))
    events: list = []
    results: list = []
    real_run = AgentLoop.run

    async def run(self, *args, send_callback, **kwargs):
        async def send(event):
            events.append(copy.deepcopy(event))
            await send_callback(event)

        result = await real_run(self, *args, send_callback=send, **kwargs)
        results.append(copy.deepcopy(result))
        return result

    evaluator = AgentEvaluator(
        rule_prompt="Did {{output}} make the refund the customer asked for?",
        model="turing_large",
        organization_id=str(user.organization_id),
        workspace_id=str(workspace.id),
        **{"output_type": "Pass/Fail", **settings},
    )
    context = ToolContext(
        user=user,
        organization=user.organization,
        workspace=workspace,
        support_session=False,
    )
    outcome: dict[str, Any]
    with (
        patch.object(FalconLLMClient, "stream_completion", model.judge()),
        patch("ai_tools.registry.registry", registry),
        patch.object(AgentLoop, "run", run),
        patch.object(AgentEvaluator, "_managed_ai_available", return_value=True),
        patch.object(AgentEvaluator, "_build_tool_context", return_value=context),
    ):
        try:
            verdict = evaluator._evaluate(False, **inputs, required_keys=["output"])
            outcome = copy.deepcopy(dict(verdict))
        except Exception as exc:  # noqa: BLE001 - its text is what the customer reads
            cause = exc if isinstance(exc, GradingError) else exc.__cause__
            outcome = {
                "raised": f"{type(exc).__name__}: {exc}",
                "code": getattr(cause, "code", None),
            }
    compare(
        f"eval_{scenario}",
        {
            "requests": model.payloads,
            "events": events,
            "loop_results": results,
            "outcome": _without_clock(outcome),
            "tokens": evaluator.token_usage,
            "unused_replies": len(model.replies),
        },
    )


def _without_clock(value: Any) -> Any:
    """Run times differ, and ``tools_used`` is a set the evaluator turns into a list."""
    if isinstance(value, dict):
        return {
            key: "<ms>"
            if key in ("runtime", "response_time", "eval_runtime_ms")
            else sorted(item)
            if key == "tools_used"
            else _without_clock(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_without_clock(item) for item in value]
    if isinstance(value, str) and value.startswith("{"):
        try:
            return json.dumps(_without_clock(json.loads(value)))
        except ValueError:
            return value
    return value
