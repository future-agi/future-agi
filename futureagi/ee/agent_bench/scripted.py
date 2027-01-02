"""A server that stands where the model would, with fixed rules instead of a model.

For the proofs that need no model, and for the rehearsal: the whole benchmark with
real arms, real tools and real transport, which costs nothing and shows how many
calls and tokens a run needs.
"""

from __future__ import annotations

import base64
import json
import re
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ee.agent_bench.recorder import DATA_URL, MODEL, ROUTE, RUN_HEADER

# On the careful side for English; codes and JSON take more tokens than prose.
CHARACTERS_PER_TOKEN = 3.0
IMAGE_TOKENS = 1_600  # a photo of 1,500 pixels. For the most, see purse.py
PDF_PAGE = re.compile(rb"/Type\s*/Page[^s]")
# How a v2 result says where its next part is.
READ_ON = re.compile(
    r'read_result\(handle="(\w+)"(?:, path="([^"]*)")?(?:, offset=(\d+))?\)'
)
_SHORTEST_PIECE = 40
_ESCAPE = re.compile(r"\\+(?:u[0-9a-fA-F]{4}|[nrt])?")
_NOT_PLAIN = re.compile(r"[^0-9A-Za-z]+")


@dataclass
class Reply:
    text: str = ""
    tools: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    status: int = 200
    model: str | None = MODEL
    finish_reason: str | None = None  # None: what fits the reply
    cut: bool = False  # break the connection in the middle
    cached: int = 0  # so much of the input came from the cache
    usage: bool = True  # False: the route does not say what was used


def tokens_of(request: dict[str, Any]) -> int:
    """A rough count: text by its length, an image or a page of a PDF as one image."""
    media = 0

    def count(match: re.Match[str]) -> str:
        nonlocal media
        pages = 1
        if match[1] == "application/pdf":
            body = base64.b64decode(match[2])
            pages = len(PDF_PAGE.findall(body))
            # The text of a page is read as well.
            media += int(len(body) / CHARACTERS_PER_TOKEN)
        media += pages * IMAGE_TOKENS
        return ""

    text = DATA_URL.sub(count, json.dumps(request, ensure_ascii=False))
    return int(len(text) / CHARACTERS_PER_TOKEN) + media


def text_of(message: dict[str, Any]) -> str:
    content = message.get("content") or ""
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content)


def plain(text: str) -> str:
    """Letters and digits only. A text inside JSON inside JSON is still the same text."""
    return _NOT_PLAIN.sub("", _ESCAPE.sub("", text))


def missing_from(text: str, shown: str) -> int:
    """How many characters of ``text`` are not in ``shown``, both plain. The text may be
    spread over several places, as when it was read part by part."""
    at = missing = 0
    while at < len(text):
        rest = len(text) - at
        piece = min(_SHORTEST_PIECE, rest)
        if text[at : at + piece] not in shown:
            missing += piece
            at += piece
            continue
        fits, too_long = piece, rest + 1
        while too_long - fits > 1:
            middle = (fits + too_long) // 2
            if text[at : at + middle] in shown:
                fits = middle
            else:
                too_long = middle
        at += fits
    return missing


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that hangs up is not worth a stack trace. A broken script is."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class ScriptedModel:
    """``answer(run_id, request)`` gives the reply. Requests are kept in ``requests``."""

    def __init__(self, answer: Callable[[str, dict[str, Any]], Reply]):
        self.answer = answer
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []

    @property
    def address(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> ScriptedModel:
        owner = self

        class Handler(_Handler):
            model = owner

        self._server = QuietServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()


class _Handler(BaseHTTPRequestHandler):
    model: ScriptedModel
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["content-length"]))
        request = json.loads(body)
        self.model.requests.append(request)
        self.model.headers.append({k.lower(): v for k, v in self.headers.items()})
        assert self.path == ROUTE
        reply = self.model.answer(self.headers.get(RUN_HEADER, ""), request)
        if reply.status != 200:
            self._send(reply.status, "application/json", b'{"error": "scripted"}')
            return
        usage: dict[str, Any] = {
            "prompt_tokens": tokens_of(request),
            "completion_tokens": int(
                len(reply.text + json.dumps(reply.tools)) / CHARACTERS_PER_TOKEN
            ),
        }
        if reply.cached:
            usage["prompt_tokens_details"] = {"cached_tokens": reply.cached}
        counted = {"usage": usage} if reply.usage else {}
        named = {} if reply.model is None else {"model": reply.model}
        tools = [
            {
                "index": index,
                "id": f"call_{len(request['messages'])}_{index}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            for index, (name, arguments) in enumerate(reply.tools)
        ]
        finish = reply.finish_reason or ("tool_calls" if tools else "stop")
        message = {
            "content": reply.text or None,
            **({"tool_calls": tools} if tools else {}),
        }
        if not request.get("stream"):
            whole = {
                **named,
                "choices": [{"message": message, "finish_reason": finish}],
                **counted,
            }
            self._send(200, "application/json", json.dumps(whole).encode())
            return
        end = {"choices": [{"delta": {}, "finish_reason": finish}]}
        chunks = [
            {**named, "choices": [{"delta": message, "finish_reason": None}]},
            # The proxy sends the usage twice.
            {**named, **end, **counted},
            {**named, "choices": [], **counted},
        ]
        lines = [b"data: %s\n\n" % json.dumps(chunk).encode() for chunk in chunks]
        if reply.cut:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", "100000")
            self.end_headers()
            self.wfile.write(lines[0])
            self.wfile.flush()
            self.close_connection = True
            self.connection.close()
            return
        self._send(200, "text/event-stream", b"".join([*lines, b"data: [DONE]\n\n"]))

    def _send(self, status: int, kind: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Reader:
    """A tireless judge without a mind: it opens every span it has not seen whole, reads
    on for as long as the arm lets it, and then gives the answer it was told to give.

    ``give(case, request)`` is that answer, as the value of ``result``. A second look is
    asked in the same form, so ``give`` answers it as well.
    """

    def __init__(
        self,
        cases: list[dict[str, Any]],
        give: Callable[[dict[str, Any], dict[str, Any]], Any],
        *,
        at_once: int = 8,
    ):
        self.cases = {case["id"]: case for case in cases}
        self.give = give
        self.at_once = at_once

    def __call__(self, run_id: str, request: dict[str, Any]) -> Reply:
        case = self.cases[run_id.split(".")[0]]
        can_call = request.get("tools") and request.get("tool_choice") != "none"
        if can_call and (calls := self._next_reads(case, request)):
            return Reply(tools=calls[: self.at_once])
        verdict = {"explanation": "Read.", "result": self.give(case, request)}
        return Reply(json.dumps(verdict))

    def _next_reads(self, case, request) -> list[tuple[str, dict[str, Any]]]:
        trace = case["inputs"].get("trace")
        if not trace:
            return []
        messages = request["messages"]
        done = {
            call["function"]["arguments"]
            for message in messages
            for call in message.get("tool_calls") or []
        }
        found = re.search(r'eval_id="([^"]+)"', text_of(messages[0]))
        wanted: list[tuple[str, dict[str, Any]]] = []
        shown = "\n".join(plain(text_of(message)) for message in messages)
        for index, span in enumerate(trace["spans"]):
            # How much of a field the overview shows depends on the number of spans.
            if not any(
                missing_from(plain(span[s]), shown) for s in ("input", "output")
            ):
                continue
            base = {"eval_id": found[1] if found else "", "root": "trace"}
            detail = {**base, "action": "span_detail", "query": span["id"]}
            wanted.append(("explore_trace", detail))
            # A second way in, for a field that came back cut without a way on.
            for name in ("input", "output"):
                if any(
                    f"{len(span[name])} chars total" in text_of(message)
                    for message in messages
                    if message["role"] == "tool"
                ):
                    path = f"spans[{index}].{name}"
                    get = {**base, "action": "get", "query": path}
                    wanted.append(("explore_trace", get))
        for message in messages:
            if message["role"] == "tool" and (
                more := READ_ON.findall(text_of(message))
            ):
                handle, path, offset = more[-1]
                arguments: dict[str, Any] = {
                    "handle": handle,
                    "offset": int(offset or 0),
                }
                if path:
                    arguments["path"] = path
                wanted.append(("read_result", arguments))
        return [call for call in wanted if json.dumps(call[1]) not in done]
