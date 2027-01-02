"""What FalconLLMClient really sends and hands on, on all five routes.

A small HTTP server stands in for the providers, so these tests read the bytes of
the request: httpx, boto3 with its signing and its binary event stream, and the
managed gateway's own transport all run as in production.
"""

from __future__ import annotations

import base64
import json
import struct
import threading
from binascii import crc32
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from ee.falcon_ai import llm_client
from ee.falcon_ai.llm_client import FalconLLMClient

ROUTES = ("managed", "openai", "vertex_ai", "anthropic", "bedrock")
OPENAI_SHAPED = ("managed", "openai", "vertex_ai")
CLAUDE = ("anthropic", "bedrock")


def in_order(value) -> str:
    """JSON text that keeps the order of the keys, so a moved key is a difference."""
    return json.dumps(value if not isinstance(value, bytes) else json.loads(value))


# ── The provider ──


def sse(*events) -> bytes:
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)


def _frame(headers: dict[str, str], payload: bytes) -> bytes:
    """One message of the AWS event stream encoding."""
    head = b"".join(
        bytes([len(name)])
        + name.encode()
        + b"\x07"
        + struct.pack(">H", len(value))
        # Every header value here is a string.
        + value.encode()
        for name, value in headers.items()
    )
    start = struct.pack(">II", 16 + len(head) + len(payload), len(head))
    message = start + struct.pack(">I", crc32(start)) + head + payload
    return message + struct.pack(">I", crc32(message))


def aws_event(event: dict) -> bytes:
    data = base64.b64encode(json.dumps(event).encode()).decode()
    headers = {":message-type": "event", ":event-type": "chunk"}
    headers[":content-type"] = "application/json"
    return _frame(headers, json.dumps({"bytes": data}).encode())


def aws_exception(kind: str, message: str) -> bytes:
    headers = {":message-type": "exception", ":exception-type": kind}
    headers[":content-type"] = "application/json"
    return _frame(headers, json.dumps({"message": message}).encode())


class Provider:
    """Answers one request after the other from ``answers`` and keeps the bodies."""

    def __init__(self):
        self.bodies: list[bytes] = []
        self.answers: list[tuple[int, dict, list]] = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            # Chunked, as the providers stream: each part arrives by itself.
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                size = int(self.headers["Content-Length"])
                provider.bodies.append(self.rfile.read(size))
                status, headers, parts = provider.answers.pop(0)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                for part in parts:
                    if callable(part):
                        part()
                    elif part:
                        self.wfile.write(b"%x\r\n%b\r\n" % (len(part), part))
                        self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        serve = {"target": self.server.serve_forever, "kwargs": {"poll_interval": 0.02}}
        threading.Thread(**serve, daemon=True).start()

    def answer(self, *parts, status=200, headers=None):
        self.answers.append((status, headers or {}, list(parts)))

    def answer_empty(self, route):
        self.answer(b"data: [DONE]\n\n" if route in OPENAI_SHAPED else b"")

    def answer_text(self, route, text="ok"):
        if route in OPENAI_SHAPED:
            choice = {"delta": {"content": text}, "finish_reason": "stop"}
            self.answer(sse({"choices": [choice]}), b"data: [DONE]\n\n")
        else:
            self.answer_claude(route, *reply(text=text))

    def answer_claude(self, route, *events):
        """Events of the Messages API, in the wrapping of the route."""
        encode = sse if route == "anthropic" else aws_event
        self.answer(*(e if callable(e) else encode(e) for e in events))


@pytest.fixture
def provider(monkeypatch, settings):
    provider = Provider()
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", provider.url)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    monkeypatch.setattr("ee.usage.deployment.DeploymentMode.is_cloud", lambda: True)
    settings.AGENTCC_INTERNAL_URL = provider.url
    settings.AGENTCC_INTERNAL_API_KEY = "test-key"
    yield provider
    provider.server.shutdown()
    provider.server.server_close()


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """The waits before a retry, which are not waited for."""
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(llm_client.asyncio, "sleep", sleep)
    return waits


def client_for(route, provider, *, v2=False, budget=None, response_format=None):
    limits = {"max_tokens": 100, "temperature": 0.2}
    if route == "managed":
        client = FalconLLMClient(**limits)
    elif route == "bedrock":
        client = FalconLLMClient(
            provider=route,
            model="m",
            bedrock_region="us-west-2",
            aws_access_key_id="test-id",
            aws_secret_access_key="test-key",
            **limits,
        )
    else:
        client = FalconLLMClient(
            provider=route, model="m", api_key="k", api_url=provider.url, **limits
        )
    client.response_format = response_format
    client.retry_budget = budget
    if v2:
        client.provider_features = "v2"
    return client


async def collect(stream) -> list[dict]:
    return [chunk async for chunk in stream]


async def body_of(client, provider, messages, tools=None, **choice) -> bytes:
    """The request of one call that gets a plain answer."""
    route = "managed" if client.use_managed_gateway else client.provider
    provider.answer_text(route)
    await collect(client.stream_completion(messages, tools, **choice))
    return provider.bodies[-1]


def read(chunks) -> tuple[str, dict[int, tuple[str, str]], str | None]:
    """Text, tool calls and finish reason, put together as ``AgentLoop`` does."""
    text, calls, finish = "", {}, None
    for chunk in chunks:
        for choice in chunk.get("choices") or []:
            finish = choice.get("finish_reason")
            text += choice["delta"].get("content") or ""
            for call in choice["delta"].get("tool_calls") or []:
                name, arguments = calls.get(call["index"], ("", ""))
                name += call["function"].get("name", "")
                arguments += call["function"].get("arguments", "")
                calls[call["index"]] = (name, arguments)
    return text, calls, finish


def tokens(chunks) -> tuple[int, int]:
    usage = [chunk["usage"] for chunk in chunks if chunk.get("usage")]
    return (
        sum(u.get("prompt_tokens", 0) for u in usage),
        sum(u.get("completion_tokens", 0) for u in usage),
    )


# ── What Claude streams ──

START = {
    "type": "message_start",
    "message": {"model": "m-full", "usage": {"input_tokens": 1000, "output_tokens": 1}},
}


def block(index, content_block, *deltas):
    return [
        {"type": "content_block_start", "index": index, "content_block": content_block},
        *({"type": "content_block_delta", "index": index, "delta": d} for d in deltas),
        {"type": "content_block_stop", "index": index},
    ]


THINKING = block(
    0,
    {"type": "thinking", "thinking": ""},
    {"type": "thinking_delta", "thinking": "hm"},
    {"type": "signature_delta", "signature": "SIG"},
)


def said(text):
    return block(1, {"type": "text", "text": ""}, {"type": "text_delta", "text": text})


def called(index, name, *arguments):
    return block(
        index,
        {"type": "tool_use", "id": f"toolu_{index}", "name": name, "input": {}},
        *({"type": "input_json_delta", "partial_json": part} for part in arguments),
    )


def ended(stop_reason, **usage):
    usage = {"input_tokens": 1000, "output_tokens": 9, **usage}
    delta = {"stop_reason": stop_reason, "stop_sequence": None}
    return [
        {"type": "message_delta", "delta": delta, "usage": usage},
        {"type": "message_stop"},
    ]


def reply(*, text="", calls=(), stop="end_turn"):
    return [START, *THINKING, *(said(text) if text else []), *calls, *ended(stop)]


OVERLOADED = {
    "type": "error",
    "error": {"type": "overloaded_error", "message": "Overloaded"},
}

# ── Switched off: exactly the requests and chunks of the client before v2 ──
#
# Written down from commit 195528bb3b, the last one before this change. The texts
# are compared with their key order.

HISTORY = """[
 {"role": "system", "content": "You check orders."},
 {"role": "user", "content": [
  {"type": "text", "text": "Is it late?"},
  {"type": "image_url", "image_url": {"url": "data:image/jpg;base64,AAAA"}},
  {"type": "file", "file": {"filename": "a.pdf",
                            "file_data": "data:application/pdf;base64,JVBERi0x"}},
  {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "mp3"}}]},
 {"role": "assistant", "content": "Looking.", "tool_calls": [
  {"id": "t1", "type": "function", "index": 0,
   "extra_content": {"google": {"thought_signature": "SIG"}},
   "function": {"name": "lookup", "arguments": "{\\"id\\": \\"A-1\\"}"}},
  {"id": "t2", "type": "function",
   "function": {"name": "lookup", "arguments": "{broken"}}]},
 {"role": "tool", "tool_call_id": "t1", "content": "Due 3 May, came 9 May."},
 {"role": "tool", "tool_call_id": "t2", "content": [{"type": "text", "text": "-"}]},
 {"role": "assistant", "content": "Yes."},
 {"role": "tool", "tool_call_id": "t0", "content": "left over"},
 {"role": "user", "content": "Sure?"}]"""

CLAUDE_HISTORY = """[
 {"role": "user", "content": [
  {"type": "text", "text": "Is it late?"},
  {"type": "image_url", "image_url": {"url": "data:image/jpg;base64,AAAA"}},
  {"type": "file", "file": {"filename": "a.pdf",
                            "file_data": "data:application/pdf;base64,JVBERi0x"}},
  {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "mp3"}}]},
 {"role": "assistant", "content": [
  {"type": "text", "text": "Looking."},
  {"type": "tool_use", "id": "t1", "name": "lookup", "input": {"id": "A-1"}},
  {"type": "tool_use", "id": "t2", "name": "lookup", "input": {}}]},
 {"role": "user", "content": [
  {"type": "tool_result", "tool_use_id": "t1", "content": "Due 3 May, came 9 May."},
  {"type": "tool_result", "tool_use_id": "t2",
   "content": [{"type": "text", "text": "-"}]}]},
 {"role": "assistant", "content": "Yes."},
 {"role": "user", "content": [
  {"type": "tool_result", "tool_use_id": "t0", "content": "left over"}]},
 {"role": "user", "content": "Sure?"}]"""

TOOL = """[{"type": "function", "function": {
 "name": "lookup", "description": "Look up an order.",
 "parameters": {"type": "object", "$defs": {"Id": {"type": "string"}},
                "properties": {"id": {"$ref": "#/$defs/Id", "title": "ID"}}}}}]"""
FLAT_TOOL = """[{"type": "function", "function": {
 "name": "lookup", "description": "Look up an order.",
 "parameters": {"type": "object",
                "properties": {"id": {"type": "string", "title": "ID"}}}}}]"""
CLAUDE_TOOL = """[{"name": "lookup", "description": "Look up an order.",
 "input_schema": {"type": "object", "$defs": {"Id": {"type": "string"}},
                  "properties": {"id": {"$ref": "#/$defs/Id", "title": "ID"}}}}]"""

VERDICT = """{"type": "json_schema", "json_schema": {"name": "verdict", "strict": true,
 "schema": {"type": "object", "$defs": {"Why": {"type": "string"}},
            "properties": {"explanation": {"$ref": "#/$defs/Why"},
                           "result": {"type": "string", "enum": ["Pass", "Fail"]}},
            "required": ["explanation", "result"], "additionalProperties": false}}}"""
FLAT_VERDICT_SCHEMA = """{"type": "object",
 "properties": {"explanation": {"type": "string"},
                "result": {"type": "string", "enum": ["Pass", "Fail"]}},
 "required": ["explanation", "result"], "additionalProperties": false}"""

MESSAGES, TOOLS = json.loads(HISTORY), json.loads(TOOL)
RESPONSE_FORMAT = json.loads(VERDICT)


def recorded(route, tools, response_format) -> str:
    """The request of 195528bb3b. ``tools`` is None, [] or ``TOOLS``."""
    if route == "managed":
        body = (
            f'{{"model": "falcon_ai", "messages": {HISTORY}, "temperature": 0.2, '
            '"max_tokens": 100, "stream": true, '
            '"stream_options": {"include_usage": true}, '
            f'"tools": {FLAT_TOOL if tools else "[]"}'
        )
    elif route in OPENAI_SHAPED:
        body = (
            f'{{"model": "m", "messages": {HISTORY}, "stream": true, '
            '"stream_options": {"include_usage": true}, "temperature": 0.2, '
            '"max_tokens": 100'
        )
        if tools:
            body += f', "tools": {FLAT_TOOL}, "tool_choice": "auto"'
    else:
        body = (
            '{"model": "m", "max_tokens": 100, "stream": true'
            if route == "anthropic"
            else '{"anthropic_version": "bedrock-2023-05-31", "max_tokens": 100'
        )
        body += f', "messages": {CLAUDE_HISTORY}, "system": "You check orders."'
        if tools:
            body += f', "tools": {CLAUDE_TOOL}'
    if response_format and route in OPENAI_SHAPED:
        body += (
            ', "response_format": {"type": "json_schema", "json_schema": '
            f'{{"name": "verdict", "strict": true, "schema": {FLAT_VERDICT_SCHEMA}}}}}'
        )
    return body + "}"


@pytest.mark.parametrize("response_format", [None, RESPONSE_FORMAT])
@pytest.mark.parametrize("tools", [None, [], TOOLS])
@pytest.mark.parametrize("route", ROUTES)
async def test_switched_off_requests_are_those_of_before(
    provider, route, tools, response_format
):
    client = client_for(route, provider, response_format=response_format)

    body = await body_of(client, provider, MESSAGES, tools)

    expected = recorded(route, tools, response_format)
    assert in_order(body) == in_order(json.loads(expected))


def _chunk(delta, finish=None, model="m", usage=None):
    chunk = {"choices": [{"delta": delta, "finish_reason": finish}], "model": model}
    return {**chunk, "usage": usage} if usage else chunk


def _call(index, call_id, name, arguments):
    if call_id is None:
        call = {"index": index, "function": {"arguments": arguments}}
    else:
        function = {"name": name, "arguments": arguments}
        call = {"index": index, "id": call_id, "function": function}
    return _chunk({"tool_calls": [call]})


SAID_AND_CALLED = [
    _chunk({"content": "Looking."}),
    _call(0, "toolu_2", "lookup", ""),
    _call(0, None, None, '{"id":'),
    _call(0, None, None, '"A-1"}'),
    _call(1, "toolu_3", "lookup", ""),
]
STARTED = _chunk(
    {}, model="m-full", usage={"prompt_tokens": 1000, "completion_tokens": 1}
)


@pytest.mark.parametrize(
    ("route", "stop", "before", "finish"),
    [
        ("anthropic", "tool_use", [STARTED], "tool_calls"),
        ("anthropic", "max_tokens", [STARTED], "max_tokens"),
        ("anthropic", "refusal", [STARTED], "stop"),
        ("bedrock", "tool_use", [], "tool_calls"),
        ("bedrock", "max_tokens", [], "stop"),
        ("bedrock", "refusal", [], "stop"),
    ],
)
async def test_switched_off_chunks_are_those_of_before(
    provider, route, stop, before, finish
):
    calls = [*called(2, "lookup", '{"id":', '"A-1"}'), *called(3, "lookup")]
    provider.answer_claude(route, *reply(text="Looking.", calls=calls, stop=stop))
    client = client_for(route, provider, response_format=RESPONSE_FORMAT)

    chunks = await collect(client.stream_with_retry(MESSAGES, TOOLS))

    usage = {"prompt_tokens": 1000, "completion_tokens": 9}
    expected = [*before, *SAID_AND_CALLED, _chunk({}, finish, usage=usage)]
    assert in_order(chunks) == in_order(expected)


# ── The tool-free call ──


@pytest.mark.parametrize("v2", [False, True])
@pytest.mark.parametrize("route", ROUTES)
async def test_choice_none_changes_nothing_else_and_survives_a_retry(
    provider, route, v2
):
    messages = [{"role": "user", "content": "Order A-1?"}, *MESSAGES[2:]]
    client = client_for(route, provider, v2=v2)
    without = json.loads(await body_of(client, provider, messages, TOOLS))
    provider.answer_empty(route)
    provider.answer_text(route, "Yes.")

    chunks = await collect(
        client.stream_with_retry(messages, TOOLS, tool_choice="none")
    )

    assert read(chunks)[0] == "Yes."
    first, second = (json.loads(body) for body in provider.bodies[1:])
    assert in_order(first) == in_order(second)
    assert first.pop("tool_choice") == ({"type": "none"} if route in CLAUDE else "none")
    assert without.pop("tool_choice", None) == (
        "auto" if route in ("openai", "vertex_ai") else None
    )
    assert in_order(first) == in_order(without)
    assert first["tools"]


@pytest.mark.parametrize("tools", [None, []])
@pytest.mark.parametrize("route", ROUTES)
async def test_without_tools_no_choice_is_sent(provider, route, tools):
    client = client_for(route, provider)
    without = await body_of(client, provider, MESSAGES, tools)

    body = await body_of(client, provider, MESSAGES, tools, tool_choice="none")

    assert body == without
    assert b"tool_choice" not in body


async def test_an_unknown_choice_is_refused_before_anything_is_sent(provider):
    client = client_for("anthropic", provider)

    with pytest.raises(ValueError, match="required"):
        await collect(client.stream_with_retry(MESSAGES, TOOLS, tool_choice="required"))

    assert provider.bodies == []


# ── v2: what goes back to the provider ──


@pytest.mark.parametrize("route", OPENAI_SHAPED)
async def test_v2_changes_no_request_of_the_openai_shaped_routes(provider, route):
    """So a Gemini signature on a tool call goes back to where it came from."""
    client = client_for(route, provider, v2=True, response_format=RESPONSE_FORMAT)

    body = await body_of(client, provider, MESSAGES, TOOLS)

    expected = recorded(route, TOOLS, RESPONSE_FORMAT)
    assert in_order(body) == in_order(json.loads(expected))
    call = json.loads(body)["messages"][2]["tool_calls"][0]
    assert call["extra_content"] == {"google": {"thought_signature": "SIG"}}


PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(8)).decode()
JPEG = base64.b64encode(b"\xff\xd8\xff\xe0" + bytes(12)).decode()
GIF = base64.b64encode(b"GIF89a" + bytes(10)).decode()
WEBP = base64.b64encode(b"RIFF\x01\x02\x03\x04WEBPVP8 ").decode()
PDF = base64.b64encode(b"%PDF-1.7").decode()


def image(url):
    return {"type": "image_url", "image_url": {"url": url}}


def claude_image(media_type, data):
    source = {"type": "base64", "media_type": media_type, "data": data}
    return {"type": "image", "source": source}


@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_history_has_only_what_claude_accepts(provider, route):
    """Claude answers an unknown field on a ``tool_use`` block with a 400."""
    thinking = {"type": "thinking", "thinking": "hm", "signature": "SIG"}
    redacted = {"type": "redacted_thinking", "data": "xx"}
    call = {
        "id": "t1",
        "type": "function",
        "index": 0,
        "name": "not this one",
        "input": {"not": "this"},
        "extra_content": {"google": {"thought_signature": "SIG"}},
        "function": {"name": "lookup", "arguments": '{"id": "A-1"}', "vendor": 1},
    }
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Is it late?"},
                {
                    "type": "file",
                    "file": {"file_data": f"data:application/pdf;base64,{PDF}"},
                },
                image(f"data:image/png;base64,{PNG}"),
            ],
        },
        # As the transcript writes a reply: other fields stand next to the text.
        {
            "role": "assistant",
            "content": "Looking.",
            "thinking_blocks": [thinking],
            "tool_calls": [call],
        },
        {
            "role": "tool",
            "tool_call_id": "t1",
            "content": [image(f"data:image/png;base64,{PNG}")],
        },
        {
            "role": "assistant",
            "content": [thinking, redacted, {"type": "text", "text": "Once more."}],
            "tool_calls": [{**call, "id": "t2"}],
        },
        {"role": "tool", "tool_call_id": "t2", "content": "Due 3 May."},
        {"role": "assistant", "content": [thinking, {"type": "text", "text": "Yes."}]},
        {"role": "user", "content": "Sure?"},
    ]

    body = await body_of(
        client_for(route, provider, v2=True), provider, messages, TOOLS
    )

    def tool_use(call_id):
        return {
            "type": "tool_use",
            "id": call_id,
            "name": "lookup",
            "input": {"id": "A-1"},
        }

    def result(call_id, content):
        return {"type": "tool_result", "tool_use_id": call_id, "content": content}

    assert json.loads(body)["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Is it late?"},
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": PDF,
                    },
                },
                claude_image("image/png", PNG),
            ],
        },
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "Looking."}, tool_use("t1")],
        },
        {"role": "user", "content": [result("t1", [claude_image("image/png", PNG)])]},
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "Once more."}, tool_use("t2")],
        },
        {"role": "user", "content": [result("t2", "Due 3 May.")]},
        {"role": "assistant", "content": [{"type": "text", "text": "Yes."}]},
        {"role": "user", "content": "Sure?"},
    ]


@pytest.mark.parametrize(
    ("declared", "data", "real"),
    [
        ("image/jpg", JPEG, "image/jpeg"),
        ("image/jpg", "AAAA", "image/jpeg"),
        ("image/PNG", "AAAA", "image/png"),
        ("application/octet-stream", PNG, "image/png"),
        ("application/octet-stream", GIF, "image/gif"),
        ("", WEBP, "image/webp"),
        # Claude refuses an image that is not what it is called.
        ("image/png", JPEG, "image/jpeg"),
    ],
)
@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_names_the_type_an_image_really_has(
    provider, route, declared, data, real
):
    # A judge's image, and an attachment of the chat, which has Claude's own form.
    blocks = [image(f"data:{declared};base64,{data}"), claude_image(declared, data)]
    messages = [{"role": "user", "content": blocks}]

    body = await body_of(client_for(route, provider, v2=True), provider, messages)

    assert json.loads(body)["messages"][0]["content"] == [claude_image(real, data)] * 2


LINK = "https://files.example/a.png"


async def test_v2_link_images_go_to_the_messages_api_as_links(provider):
    messages = [{"role": "user", "content": [image(LINK)]}]
    client = client_for("anthropic", provider, v2=True)

    body = await body_of(client, provider, messages)

    source = {"type": "url", "url": LINK}
    assert json.loads(body)["messages"][0]["content"] == [
        {"type": "image", "source": source}
    ]


async def test_v2_blocks_in_claudes_own_form_go_through_unchanged(provider):
    pdf = {"type": "base64", "media_type": "application/pdf", "data": PDF}
    blocks = [
        {"type": "text", "text": "Is it late?"},
        {"type": "document", "source": pdf},
        {"type": "image", "source": {"type": "url", "url": LINK}},
    ]
    client = client_for("anthropic", provider, v2=True)

    body = await body_of(client, provider, [{"role": "user", "content": blocks}])

    assert json.loads(body)["messages"][0]["content"] == blocks


def audio_block():
    return {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "mp3"}}


UNREADABLE = [
    pytest.param(audio_block(), "audio", id="audio"),
    pytest.param(
        {"type": "video_url", "video_url": {"url": LINK}}, "video", id="video"
    ),
    pytest.param(image("data:image/svg+xml;base64,PHN2Zz4="), "image", id="svg"),
    pytest.param(
        image("data:application/octet-stream;base64,AAAA"), "image", id="bytes"
    ),
    pytest.param(image("data:image/png;base64,"), "image", id="empty image"),
    pytest.param(
        {"type": "file", "file": {"file_data": "data:text/csv;base64,AAAA"}},
        "file",
        id="csv",
    ),
    pytest.param(
        {"type": "file", "file": {"file_data": "data:application/pdf;base64,"}},
        "file",
        id="empty pdf",
    ),
    pytest.param({"type": "file", "file": {"file_id": "f1"}}, "file", id="file id"),
]


@pytest.mark.parametrize(
    ("route", "unreadable", "named"),
    [
        *(
            pytest.param(route, *p.values, id=f"{route} {p.id}")
            for route in CLAUDE
            for p in UNREADABLE
        ),
        # Bedrock takes the image itself, never its address.
        pytest.param("bedrock", image(LINK), "image", id="bedrock link"),
    ],
)
async def test_v2_what_claude_cannot_read_fails_before_it_is_sent_or_paid(
    provider, monkeypatch, route, unreadable, named
):
    from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError

    paid = []
    monkeypatch.setattr(llm_client, "mark_paid_dispatch", lambda: paid.append(1))
    client = client_for(route, provider, v2=True, budget=1)
    text = {"type": "text", "text": "Listen."}
    await body_of(client, provider, [{"role": "user", "content": [text]}])
    assert (len(provider.bodies), len(paid)) == (1, 1)

    # The judge shows this error's own words on the failed eval.
    with pytest.raises(ProviderRequestRefusalError, match=f"cannot read .*{named}"):
        messages = [{"role": "user", "content": [text, unreadable]}]
        await collect(client.stream_with_retry(messages))

    assert (len(provider.bodies), len(paid), client.retry_budget) == (1, 1, 1)


# ── v2: the answer schema ──


@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_sends_the_answer_schema(provider, route):
    client = client_for(route, provider, v2=True, response_format=RESPONSE_FORMAT)

    body = json.loads(await body_of(client, provider, MESSAGES[-1:], TOOLS))

    assert body["output_config"] == {
        "format": {"type": "json_schema", "schema": json.loads(FLAT_VERDICT_SCHEMA)}
    }
    assert "response_format" not in body


@pytest.mark.parametrize("model", ["claude-opus-4-6", "claude-haiku-4-5"])
@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_the_answer_schema_leaves_the_reasoning_effort_as_it_is(
    provider, route, model
):
    """Claude takes both in ``output_config``. Without a schema it is the old request."""

    async def options(**kwargs):
        client = client_for(route, provider, **kwargs)
        client.model, client.reasoning_effort = model, "high"
        body = await body_of(client, provider, MESSAGES[-1:], TOOLS)
        return json.loads(body).get("output_config", {})

    before = await options()
    both = await options(v2=True, response_format=RESPONSE_FORMAT)

    assert before == ({"effort": "high"} if "opus" in model else {})
    assert both.pop("format")["type"] == "json_schema"
    assert both == before == await options(v2=True)


@pytest.mark.parametrize(
    "form",
    [{"type": "json_object"}, {"type": "json_schema", "json_schema": {"name": "x"}}],
)
async def test_v2_leaves_out_a_form_claude_does_not_know(provider, monkeypatch, form):
    llm_client._log_answer_form_left_out.cache_clear()
    logged = []
    monkeypatch.setattr(
        llm_client.logger, "warning", lambda event, **_: logged.append(event)
    )
    client = client_for("anthropic", provider, v2=True, response_format=form)

    for _ in range(3):
        body = await body_of(client, provider, MESSAGES[-1:])
        assert "output_config" not in json.loads(body)

    assert logged == ["claude_answer_form_left_out"]


def aws_refusal(message):
    return {
        "status": 400,
        "headers": {"x-amzn-ErrorType": "ValidationException"},
    }, json.dumps({"message": message}).encode()


def answer_missed_schema(provider, route, how):
    """All the ways a schema can fail on the two routes."""
    half = [START, *said('{"explanation": "half'), *called(2, "lookup")]
    if how == "stop reason":
        provider.answer_claude(route, *half, *ended("schema_enforcement_failed"))
    elif how == "refused":
        message = "output_config: Extra inputs are not permitted"
        if route == "bedrock":
            how, body = aws_refusal(message)
            provider.answer(body, **how)
        else:
            error = {"type": "invalid_request_error", "message": message}
            body = json.dumps({"type": "error", "error": error}).encode()
            provider.answer(body, status=400)
    elif how == "first stream event":
        provider.answer(aws_exception("validationException", "?"))
    else:
        provider.answer(
            *(aws_event(e) for e in half), aws_exception("validationException", "?")
        )


MISSED = [
    ("anthropic", "stop reason", (1000, 9)),
    ("anthropic", "refused", (0, 0)),
    ("bedrock", "refused", (0, 0)),
    ("bedrock", "first stream event", (0, 0)),
    ("bedrock", "stream error", (1000, 1)),
]


@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_the_final_answer_without_tools_keeps_the_schema(
    provider, waits, route
):
    """The call that gives a verdict forbids tools and asks for the schema at once."""
    client = client_for(
        route, provider, v2=True, budget=1, response_format=RESPONSE_FORMAT
    )
    answer_missed_schema(provider, route, "refused")
    provider.answer_text(route, "Yes.")

    await collect(client.stream_with_retry(MESSAGES[-1:], TOOLS, tool_choice="none"))

    first, second = (json.loads(body) for body in provider.bodies)
    assert first["output_config"]
    assert "output_config" not in second
    assert first["tool_choice"] == second["tool_choice"] == {"type": "none"}
    assert first["tools"] == second["tools"]


@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_replies_that_break_off_again_and_again_end_in_an_error(
    provider, waits, route
):
    """Never in silence: a turn without an answer and without an error looks done."""
    client = client_for(route, provider, v2=True)
    for _ in range(3):
        provider.answer_claude(route, START, OVERLOADED)

    with pytest.raises(llm_client.ClaudeReplyError):
        await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert len(provider.bodies) == 3


@pytest.mark.parametrize(("route", "how", "spent"), MISSED)
async def test_v2_a_missed_schema_is_asked_again_once_without_it(
    provider, waits, route, how, spent
):
    """The void reply's text and tool calls are not seen, but its tokens count."""
    client = client_for(
        route, provider, v2=True, budget=1, response_format=RESPONSE_FORMAT
    )
    answer_missed_schema(provider, route, how)
    provider.answer_claude(route, *reply(text='{"result": "Pass"}'))

    chunks = await collect(client.stream_with_retry(MESSAGES[-1:], TOOLS))

    assert read(chunks) == ('{"result": "Pass"}', {}, "stop")
    assert tokens(chunks) == (1000 + spent[0], 9 + spent[1])
    first, second = (json.loads(body) for body in provider.bodies)
    assert first.pop("output_config")
    assert first == second
    assert (client.retry_budget, len(waits)) == (0, 1)
    # The recovery is spent, so the rest of the run must not meet this again.
    body = await body_of(client, provider, MESSAGES[-1:], TOOLS)
    assert json.loads(body) == second


@pytest.mark.parametrize(("route", "how", "spent"), MISSED)
async def test_v2_a_missed_schema_without_a_recovery_is_an_error(
    provider, route, how, spent
):
    client = client_for(
        route, provider, v2=True, budget=0, response_format=RESPONSE_FORMAT
    )
    answer_missed_schema(provider, route, how)
    chunks = []

    with pytest.raises((llm_client.ClaudeReplyError, httpx.HTTPStatusError)):
        async for chunk in client.stream_with_retry(MESSAGES[-1:], TOOLS):
            chunks.append(chunk)

    assert read(chunks)[:2] == ("", {})
    assert tokens(chunks) == spent
    assert len(provider.bodies) == 1


async def test_v2_a_request_that_stays_refused_keeps_the_providers_reason(provider):
    client = client_for(
        "anthropic", provider, v2=True, budget=1, response_format=RESPONSE_FORMAT
    )
    for reason in ("first", "second"):
        provider.answer(reason.encode(), status=400)

    with pytest.raises(httpx.HTTPStatusError) as caught:
        await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert caught.value.response.text == "second"
    assert len(provider.bodies) == 2


async def test_v2_waits_when_the_schema_is_still_being_compiled(provider):
    client = client_for(
        "anthropic", provider, v2=True, budget=1, response_format=RESPONSE_FORMAT
    )
    provider.answer(b"{}", status=529)
    provider.answer_text("anthropic", "ok")

    chunks = await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert read(chunks)[0] == "ok"
    assert provider.bodies[0] == provider.bodies[1]


@pytest.mark.parametrize("v2", [False, True])
@pytest.mark.parametrize("budget", [None, 1], ids=["chat", "judge"])
async def test_an_overloaded_claude_is_asked_again(provider, v2, budget):
    client = client_for("anthropic", provider, v2=v2, budget=budget)
    provider.answer(b"{}", status=529)
    provider.answer_text("anthropic", "ok")

    chunks = await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert read(chunks)[0] == "ok"
    assert len(provider.bodies) == 2


@pytest.mark.parametrize("v2", [False, True])
async def test_without_a_schema_a_refusal_is_not_repeated(provider, v2):
    client = client_for("anthropic", provider, v2=v2, budget=1)
    provider.answer(b"{}", status=400)

    with pytest.raises(httpx.HTTPStatusError):
        await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert (len(provider.bodies), client.retry_budget) == (1, 1)


async def test_v2_bedrock_errors_that_are_not_about_a_schema_are_not_repeated(provider):
    client = client_for("bedrock", provider, v2=True, budget=1)
    how, body = aws_refusal("max_tokens is too large")
    provider.answer(body, **how)
    with pytest.raises(llm_client.ClaudeReplyError, match="max_tokens is too large"):
        await collect(client.stream_with_retry(MESSAGES[-1:]))

    client.response_format = RESPONSE_FORMAT
    denied = {"x-amzn-ErrorType": "AccessDeniedException"}
    provider.answer(b'{"message": "no"}', status=403, headers=denied)
    with pytest.raises(llm_client.ClaudeReplyError, match="no"):
        await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert (len(provider.bodies), client.retry_budget) == (2, 1)


# ── v2: how a reply ends ──

FULL_CALLS = {0: ("lookup", '{"id": "A-1"}'), 1: ("list_all", "")}


@pytest.mark.parametrize(
    ("stop", "finish", "calls"),
    [
        ("tool_use", "tool_calls", FULL_CALLS),
        ("end_turn", "stop", FULL_CALLS),
        ("max_tokens", "max_tokens", FULL_CALLS),
        ("model_context_window_exceeded", "max_tokens", FULL_CALLS),
        # A refusal can fall into the middle of a call, so none of them may run.
        ("refusal", "refusal", {}),
    ],
)
@pytest.mark.parametrize("response_format", [None, RESPONSE_FORMAT])
@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_says_why_a_reply_ended(
    provider, route, response_format, stop, finish, calls
):
    """The host reads from this that a reply was cut, and does not run a cut call."""
    client = client_for(route, provider, v2=True, response_format=response_format)
    parts = [*called(2, "lookup", '{"id": ', '"A-1"}'), *called(4, "list_all")]
    provider.answer_claude(route, *reply(text="Looking.", calls=parts, stop=stop))

    chunks = await collect(client.stream_with_retry(MESSAGES[-1:], TOOLS))

    assert read(chunks) == ("Looking.", calls, finish)
    # Both usage events report running totals, not two amounts to add.
    assert tokens(chunks) == (1000, 9)
    assert "SIG" not in in_order(chunks)


@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_counts_the_input_that_only_the_first_event_reports(provider, route):
    end = ended("end_turn")
    del end[0]["usage"]["input_tokens"]
    provider.answer_claude(route, START, *said("Yes."), *end)

    client = client_for(route, provider, v2=True)
    chunks = await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert tokens(chunks) == (1000, 9)


@pytest.mark.parametrize("last_says_it_too", [True, False])
@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_counts_the_input_from_claudes_prompt_cache(
    provider, route, last_says_it_too
):
    cached = {"cache_read_input_tokens": 5000, "cache_creation_input_tokens": 300}
    start = json.loads(json.dumps(START))
    start["message"]["usage"].update(cached)
    end = ended("end_turn", **(cached if last_says_it_too else {}))
    provider.answer_claude(route, start, *said("Yes."), *end)

    client = client_for(route, provider, v2=True)
    chunks = await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert tokens(chunks) == (6300, 9)


@pytest.mark.parametrize("route", ["openai", "vertex_ai"])
async def test_v2_counts_the_thinking_that_google_leaves_out(provider, route):
    """Google: 46 written and 112 thought make a total of prompt + 158. OpenAI has
    the thinking in both numbers, so nothing may be added there."""
    usage = {"prompt_tokens": 1000, "completion_tokens": 46, "total_tokens": 1158}
    provider.answer(sse(_chunk({"content": "Yes."}, "stop", usage=usage)))
    plain = {"prompt_tokens": 1000, "completion_tokens": 158, "total_tokens": 1158}
    provider.answer(sse(_chunk({"content": "Yes."}, "stop", usage=plain)))

    client = client_for(route, provider, v2=True)
    for _ in range(2):
        chunks = await collect(client.stream_with_retry(MESSAGES[-1:]))
        assert tokens(chunks) == (1000, 158)


async def test_v2_counts_a_running_total_once(provider):
    usages = [
        {"prompt_tokens": 1000, "completion_tokens": n, "total_tokens": 1000 + n}
        for n in (1, 5, 9)
    ]
    chunks = [_chunk({"content": "a"}, usage=usage) for usage in usages]
    provider.answer(sse(*chunks, _chunk({}, "stop")))

    client = client_for("openai", provider, v2=True)

    assert tokens(await collect(client.stream_with_retry(MESSAGES[-1:]))) == (1000, 9)


@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_chat_text_is_passed_on_while_the_reply_still_runs(provider, route):
    go_on = threading.Event()
    waited = []

    def hold():
        waited.append(go_on.wait(20))

    start, first, stop = said("First. ")
    second = {**first, "delta": {"type": "text_delta", "text": "Second."}}
    provider.answer_claude(
        route, START, start, first, hold, second, stop, *ended("end_turn")
    )
    text = ""
    async for chunk in client_for(route, provider, v2=True).stream_completion(
        MESSAGES[-1:]
    ):
        text += chunk["choices"][0]["delta"].get("content") or ""
        if text == "First. ":
            go_on.set()

    assert (text, waited) == ("First. Second.", [True])


BREAKS = {
    "error event": [OVERLOADED],
    "no end": [],
}


@pytest.mark.parametrize("how", BREAKS)
@pytest.mark.parametrize("budget", [None, 1], ids=["chat", "judge"])
@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_a_reply_that_breaks_off_early_is_asked_again(
    provider, route, budget, how
):
    client = client_for(
        route,
        provider,
        v2=True,
        budget=budget,
        response_format=RESPONSE_FORMAT if budget else None,
    )
    provider.answer_claude(route, START, *called(2, "lookup", "{}"), *BREAKS[how])
    provider.answer_text(route, "Yes.")

    chunks = await collect(client.stream_with_retry(MESSAGES[-1:], TOOLS))

    assert read(chunks) == ("Yes.", {}, "stop")
    # This was not about the schema, so the second request still has it.
    assert provider.bodies[0] == provider.bodies[1]


@pytest.mark.parametrize("how", BREAKS)
@pytest.mark.parametrize("route", CLAUDE)
async def test_v2_half_a_reply_is_an_error_and_not_an_answer(provider, route, how):
    client = client_for(route, provider, v2=True)
    provider.answer_claude(
        route, START, *said("Half of "), *called(2, "lookup", "{}"), *BREAKS[how]
    )
    chunks = []

    with pytest.raises(llm_client.ClaudeReplyError):
        async for chunk in client.stream_with_retry(MESSAGES[-1:], TOOLS):
            chunks.append(chunk)

    # The user has read the text, so it is not asked for a second time.
    assert read(chunks) == ("Half of ", {}, None)
    assert len(provider.bodies) == 1


async def test_v2_a_throttled_bedrock_stream_is_asked_again_with_its_schema(provider):
    client = client_for(
        "bedrock", provider, v2=True, budget=1, response_format=RESPONSE_FORMAT
    )
    provider.answer(aws_event(START), aws_exception("throttlingException", "slow down"))
    provider.answer_text("bedrock", "Yes.")

    chunks = await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert read(chunks)[0] == "Yes."
    assert provider.bodies[0] == provider.bodies[1]


# ── A judge's reply that is cut, servers that leave out a space, and refusals ──


def cut():
    """The connection ends in the middle of the reply."""
    raise ConnectionAbortedError("the test cuts this reply")


def half_a_reply(route):
    if route == "anthropic":
        return [*map(sse, [START, *said("Half of ")]), cut]
    choice = {"delta": {"content": "Half of "}, "finish_reason": None}
    return [sse({"choices": [choice]}), cut]


@pytest.mark.parametrize("v2", [False, True])
@pytest.mark.parametrize("route", ["openai", "anthropic"])
async def test_a_judges_reply_that_is_cut_is_asked_for_once_more(provider, route, v2):
    client = client_for(route, provider, v2=v2, budget=1)
    provider.answer(*half_a_reply(route))
    provider.answer_text(route, "Yes.")

    chunks = await collect(client.stream_with_retry(MESSAGES[-1:]))

    # The loop drops what came before this mark.
    [again] = [n for n, chunk in enumerate(chunks) if chunk.get("restarted")]
    assert read(chunks[:again])[0] == "Half of "
    assert read(chunks[again + 1 :])[0] == "Yes."
    assert (len(provider.bodies), client.retry_budget) == (2, 0)


@pytest.mark.parametrize("v2", [False, True])
@pytest.mark.parametrize("route", ["openai", "anthropic"])
@pytest.mark.parametrize("budget", [None, 0], ids=["chat", "judge without a repeat"])
async def test_a_cut_reply_that_somebody_has_read_stays_an_error(
    provider, route, v2, budget
):
    client = client_for(route, provider, v2=v2, budget=budget)
    provider.answer(*half_a_reply(route))

    with pytest.raises(httpx.RemoteProtocolError):
        await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert len(provider.bodies) == 1


@pytest.mark.parametrize("v2", [False, True])
@pytest.mark.parametrize("route", ["openai", "anthropic"])
async def test_a_server_that_leaves_out_the_space_is_understood(provider, route, v2):
    client = client_for(route, provider, v2=v2)
    provider.answer_text(route, "Yes.")
    status, headers, parts = provider.answers.pop()
    tight = [part.replace(b"data: ", b"data:") for part in parts]
    provider.answer(b": a comment\n\ndata:\n\n", *tight, status=status, headers=headers)

    chunks = await collect(client.stream_completion(MESSAGES[-1:]))

    assert read(chunks)[0] == "Yes."


@pytest.mark.parametrize("v2", [False, True])
async def test_what_amazon_answered_stays_with_the_error(provider, v2):
    from botocore.exceptions import ClientError

    client = client_for("bedrock", provider, v2=v2, budget=1)
    how, body = aws_refusal("The provided model identifier is invalid.")
    provider.answer(body, **how)

    with pytest.raises(RuntimeError) as raised:
        await collect(client.stream_with_retry(MESSAGES[-1:]))

    assert isinstance(raised.value.__cause__, ClientError)


@pytest.mark.parametrize("v2", [False, True])
@pytest.mark.parametrize("route", ["openai", *CLAUDE])
async def test_a_refusal_is_told_from_an_empty_answer(provider, route, v2):
    client = client_for(route, provider, v2=v2)
    if route == "openai":
        no = {"delta": {"refusal": "I can't help."}, "finish_reason": None}
        end = {"delta": {}, "finish_reason": "stop"}
        provider.answer(*(sse({"choices": [choice]}) for choice in (no, end)))
    else:
        provider.answer_claude(route, START, *ended("refusal"))

    chunks = await collect(client.stream_completion(MESSAGES[-1:]))

    assert client.reply_was_refused
    # A chat of the old loop goes on seeing what it always saw.
    if route != "openai":
        assert read(chunks)[2] == ("refusal" if v2 else "stop")
    provider.answer_text(route)
    await collect(client.stream_completion(MESSAGES[-1:]))
    assert not client.reply_was_refused
