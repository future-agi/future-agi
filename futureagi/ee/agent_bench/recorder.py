"""A small relay in front of the model address, the same for every arm.

It is OpenAI-shaped and listens on 127.0.0.1. Each run has its own path, so a
request is known by its run without a mark in the request itself. The relay adds
the key, sends the one model of the benchmark whatever was asked for, checks which
model answered, and keeps request, reply, usage and time. Django's own token counts
are not used: they add up repeated usage chunks and miss cached input.

A key is read from the environment at the moment of a request and goes nowhere but
into that request.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote, unquote

import httpx

from ee.evals.localizer.agentcc_transport import gateway_tls_verify

DEFAULT_MODEL = "claude-opus-5-6"
# As the route knows it, for example vertex_ai/gemini-3.7-flash on our gateway.
ROUTE_MODEL = os.environ.get("AGENT_BENCH_MODEL") or DEFAULT_MODEL
MODEL = ROUTE_MODEL.rpartition("/")[2]


# List prices in US dollars per million tokens, as of 2027-01-01.
PRICES: dict[str, dict[str, float]] = {
    name: {"input": new, "cache_write": written, "cached": cached, "output": output}
    for name, new, written, cached, output in (
        ("claude-opus-5-6", 4.0, 5.0, 0.2, 20.0),
        ("gpt-6.3-astra", 8.0, 10.0, 0.4, 40.0),
        ("gemini-3.7-flash", 1.5, 1.5, 0.15, 7.5),
        ("gemini-3.5-flash-lite", 0.3, 0.3, 0.03, 2.5),
        ("gemini-3.1-flash-lite", 0.25, 0.25, 0.025, 1.5),
    )
}


def price_of(model: str) -> dict[str, float]:
    if model not in PRICES:
        raise ValueError(f"No price is known for {model}: {', '.join(PRICES)}.")
    return PRICES[model]


def is_model(named: str | None, model: str) -> bool:
    """Whether a reply names this model: as it is, as ``google/<model>``, or with the
    date of its snapshot. A smaller sister or another version is another model."""
    return bool(
        re.fullmatch(
            rf"(?:google/)?{re.escape(model)}(?:-\d{{8}}|-\d{{4}}-\d\d-\d\d)?",
            named or "",
        )
    )


DUMMY_KEY = "agent-bench-no-key"
ROUTE = "/v1/chat/completions"
# Names the run to a scripted model. Never sent to a real one.
RUN_HEADER = "x-agent-bench-run"
UPSTREAM_TIMEOUT_SECONDS = 300.0
# A request that failed on its way. Never a sign of a wrong judge.
TRANSPORT_STATUS = frozenset({0, 408, 409, 425, 429, 500, 502, 503, 504, 529})
# What the arm gets once the recorder has stopped. No client retries it.
HALTED_STATUS = 424
_RUN_PATH = re.compile(r"^/run/([^/]+)(/.*)$")
DATA_URL = re.compile(r"data:([\w/+.\-]+);base64,([A-Za-z0-9+/=]{200,})")


class BenchmarkHalted(RuntimeError):
    """The whole benchmark stops here. Finished runs stay and are skipped next time."""

    def __init__(self, reason: str):
        super().__init__(f"The benchmark has stopped: {reason}")
        self.reason = reason


@dataclass
class Call:
    number: int
    request: dict[str, Any]
    asked_model: str
    status: int = 0
    model: str | None = None
    text: str = ""
    tool_calls: list[dict[str, str]] = field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0
    held_seconds: float = 0.0
    error: str | None = None

    @property
    def failed_in_transport(self) -> bool:
        return self.error in _TRANSPORT_ERRORS or (
            self.error is not None and self.status in TRANSPORT_STATUS
        )


_HALTING = frozenset(
    {
        "halted",
        "price_unknown",
        "recorder_crash",
        "status_402",
        "wrong_model",
        "status_401",
        "status_403",
        "status_404",
        "status_503",
    }
)
_TRANSPORT_ERRORS = frozenset({"no_connection", "timed_out", "cut_off", "empty_stream"})


def full_price_usd(usage: dict[str, Any], model: str = MODEL) -> float:
    """Every token of the input at the full price, from the cache or not. The limits of
    cost are read from this. A user pays it where the product counts the tokens itself;
    the hosted gateway charges cached tokens at their own price, as ``cost_usd`` does."""
    price = price_of(model)
    return (
        float(
            usage.get("input_tokens", 0) * price["input"]
            + usage.get("output_tokens", 0) * price["output"]
        )
        / 1_000_000
    )


def cost_usd(usage: dict[str, int], model: str = MODEL) -> float:
    """With the cached tokens at their own price, as far as the route reports them."""
    price = price_of(model)
    plain = (
        usage.get("input_tokens", 0)
        - usage.get("cached_tokens", 0)
        - usage.get("cache_write_tokens", 0)
    )
    return (
        max(plain, 0) * price["input"]
        + usage.get("cached_tokens", 0) * price["cached"]
        + usage.get("cache_write_tokens", 0) * price["cache_write"]
        + usage.get("output_tokens", 0) * price["output"]
    ) / 1_000_000


def read_usage(reported: dict[str, Any]) -> dict[str, int]:
    """The provider's usage object in our four numbers. ``input_tokens`` is all input,
    cached or not."""
    details = reported.get("prompt_tokens_details") or {}
    cached = int(
        details.get("cached_tokens") or reported.get("cache_read_input_tokens") or 0
    )
    written = int(
        details.get("cache_creation_tokens")
        or details.get("cache_write_tokens")
        or reported.get("cache_creation_input_tokens")
        or 0
    )
    total = int(reported.get("prompt_tokens") or reported.get("input_tokens") or 0)
    output = int(
        reported.get("completion_tokens") or reported.get("output_tokens") or 0
    )
    if reported.get("prompt_tokens") and total >= cached + written:
        # Google's OpenAI form leaves the thinking out of completion_tokens only.
        output = max(output, int(reported.get("total_tokens") or 0) - total)
    if total < cached + written:
        # Counted without the cached part, as the Claude API does.
        total += cached + written
    return {
        "input_tokens": total,
        "cached_tokens": cached,
        "cache_write_tokens": written,
        "output_tokens": output,
    }


class Tape:
    """Everything one run asked the model, in order."""

    def __init__(self, recorder: Recorder, run_id: str):
        self.run_id = run_id
        self.calls: list[Call] = []
        self.closed = False
        self.refused = 0  # requests turned away because the recorder had stopped
        self._recorder = recorder
        self._open = 0  # requests whose record is still being written
        self._changed = threading.Condition()

    def _count_open(self, change: int) -> None:
        with self._changed:
            self._open += change
            self._changed.notify_all()

    def settle(self, seconds: float = 10.0) -> None:
        """Wait for the records. An arm has its answer a moment before the relay has
        written down the time; a cancelled request can stay open for longer."""
        with self._changed:
            self._changed.wait_for(lambda: not self._open, timeout=seconds)

    @property
    def base_url(self) -> str:
        return f"{self._recorder.address}/run/{quote(self.run_id, safe='')}"

    def client_kwargs(self) -> dict[str, Any]:
        """For ``FalconLLMClient(**...)``: an ordinary OpenAI-shaped provider."""
        return {
            "provider": "openai",
            "model": self._recorder.model,
            "api_key": DUMMY_KEY,
            "api_url": self.base_url,
            "require_explicit_credentials": True,
        }

    def close(self) -> None:
        self.closed = True

    def usage(self) -> dict[str, Any]:
        names = ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens")
        totals: dict[str, Any] = {
            name: sum(call.usage.get(name, 0) for call in self.calls) for name in names
        }
        return {
            "calls": len(self.calls),
            **totals,
            "cost_usd": round(cost_usd(totals, self._recorder.model), 6),
            "retries": sum(call.failed_in_transport for call in self.calls[:-1]),
            "helper_calls": sum(
                call.asked_model != self._recorder.model for call in self.calls
            ),
            # A finished reply whose usage never came: its cost is not in the total.
            "usage_missing": sum(
                not call.usage and call.error is None for call in self.calls
            ),
        }

    @property
    def held_seconds(self) -> float:
        return sum(call.held_seconds for call in self.calls)

    @property
    def touched_by_halt(self) -> bool:
        """Whether the end of the benchmark cut into this run."""
        return self.refused > 0 or any(call.error in _HALTING for call in self.calls)

    @property
    def ended_in_transport_error(self) -> bool:
        return bool(self.calls) and self.calls[-1].failed_in_transport


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """An arm that hangs up is noted in its call, not printed."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class Recorder:
    def __init__(
        self,
        *,
        upstream: str | None = None,
        key_env: str = "ANTHROPIC_AUTH_TOKEN",
        log_path: Path | None = None,
        max_in_flight: int = 2,
        per_minute: int = 40,
        max_calls: int | None = None,
        name_runs: bool = False,
        route_model: str = ROUTE_MODEL,
    ):
        self.route_model = route_model
        self.model = route_model.rpartition("/")[2]
        price_of(self.model)  # without one nothing may start
        address = (
            upstream
            or os.environ.get("AGENT_BENCH_UPSTREAM")
            or os.environ.get("ANTHROPIC_BASE_URL")
            or ""
        )
        if not address:
            raise ValueError("Set AGENT_BENCH_UPSTREAM to the model address.")
        self._upstream = address.rstrip("/").removesuffix("/v1")
        self._key_env = key_env
        self._log_path = Path(log_path) if log_path else None
        self._slots = threading.BoundedSemaphore(max_in_flight)
        self._per_minute = per_minute
        self._max_calls = max_calls
        self._name_runs = name_runs
        self._sent: deque[float] = deque()
        self._made = 0
        self._lock = threading.Lock()
        self._tapes: dict[str, Tape] = {}
        self._server: ThreadingHTTPServer | None = None
        self._client: httpx.Client | None = None
        self.halted: str | None = None
        self._busy = False  # whether the last reply was a 503

    # ── Life ──

    @property
    def address(self) -> str:
        if self._server is None:
            raise RuntimeError("The recorder is not running.")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> Self:
        if not self._name_runs and not os.environ.get(self._key_env):
            # Later it would look like a model that cannot be reached.
            raise ValueError(f"{self._key_env} is not set.")
        if self._log_path:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
        # No proxy settings from the environment: the address given is the address used.
        self._client = httpx.Client(
            timeout=UPSTREAM_TIMEOUT_SECONDS,
            trust_env=False,
            verify=gateway_tls_verify(),
        )
        recorder: Recorder = self

        class Handler(_Handler):
            owner = recorder

        self._server = _Server(("127.0.0.1", 0), Handler)
        threading.Thread(
            target=self._server.serve_forever, name="agent-bench-recorder", daemon=True
        ).start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        if self._client:
            self._client.close()

    def open_run(self, run_id: str) -> Tape:
        with self._lock:
            if run_id in self._tapes:
                raise ValueError(f"Run {run_id} is open already.")
            tape = self._tapes[run_id] = Tape(self, run_id)
        return tape

    def forget(self, tape: Tape) -> None:
        """Close a run and let its requests go from memory."""
        tape.close()
        tape.settle()
        with self._lock:
            self._tapes.pop(tape.run_id, None)

    def halt(self, reason: str) -> None:
        with self._lock:
            self.halted = self.halted or reason

    def raise_if_halted(self) -> None:
        if self.halted:
            raise BenchmarkHalted(self.halted)

    # ── Pace ──

    @contextmanager
    def _slot(self) -> Iterator[None]:
        """At most ``max_in_flight`` requests at once and ``per_minute`` in any minute."""
        with self._slots:
            while True:
                with self._lock:
                    now = time.monotonic()
                    while self._sent and now - self._sent[0] >= 60:
                        self._sent.popleft()
                    if len(self._sent) < self._per_minute:
                        self._sent.append(now)
                        break
                    wait = 60 - (now - self._sent[0])
                time.sleep(max(wait, 0.01))
            yield

    # ── One request ──

    def begin(self, run_id: str, body: dict[str, Any]) -> Call | None:
        """The record of a new request, or None when it may not be made."""
        with self._lock:
            tape = self._tapes.get(run_id)
            if tape is None or tape.closed:
                return None
            if self._max_calls is not None and self._made >= self._max_calls:
                self.halted = self.halted or "call_limit"
            if self.halted:
                tape.refused += 1
                return None
            self._made += 1
            call = Call(
                number=len(tape.calls) + 1,
                request=body,
                asked_model=str(body.get("model") or ""),
            )
            tape.calls.append(call)
            tape._count_open(+1)
            return call

    def send(self, run_id: str, body: dict[str, Any]) -> Any:
        """Open the request upstream. The key exists only inside this call."""
        key = os.environ.get(self._key_env, "")
        return self._client.stream(  # type: ignore[union-attr]
            "POST",
            f"{self._upstream}{ROUTE}",
            content=json.dumps({**body, "model": self.route_model}).encode(),
            headers={
                "content-type": "application/json",
                "accept-encoding": "identity",
                **({"authorization": f"Bearer {key}"} if key else {}),
                **({RUN_HEADER: run_id} if self._name_runs else {}),
            },
        )

    def too_busy(self, status: int) -> bool:
        """503 stops everything: house rule for Claude. Google says it when a model is
        overloaded, so elsewhere one may be tried again. The next in a row stops too."""
        with self._lock:
            before, self._busy = self._busy, status == 503
        return self._busy and (before or self.model.startswith("claude-"))

    def finish(self, run_id: str, call: Call) -> None:
        """The call is over: write it to the log, then let the run go on."""
        tape = self._tapes.get(run_id)
        try:
            self._note(run_id, call, tape)
        finally:
            if tape:
                tape._count_open(-1)

    def _note(self, run_id: str, call: Call, tape: Tape | None) -> None:
        if self._log_path is None:
            return
        with self._lock:
            before: dict[str, Any] = {}
            if tape and call.number > 1:
                before = tape.calls[call.number - 2].request
            line = json.dumps(_log_entry(run_id, call, before), ensure_ascii=False)
            key = os.environ.get(self._key_env, "")
            if key and key in line:
                line = line.replace(key, "[key]")
            with self._log_path.open("a", encoding="utf-8") as log:
                log.write(line + "\n")


def _log_entry(run_id: str, call: Call, before: dict[str, Any]) -> dict[str, Any]:
    """A transcript is sent whole each time, so only what is new is written."""
    messages = call.request.get("messages") or []
    earlier = before.get("messages") or []
    same = 0
    while same < min(len(messages), len(earlier)) and messages[same] == earlier[same]:
        same += 1
    request = {k: v for k, v in call.request.items() if k != "messages"}
    if request.get("tools") and request.get("tools") == before.get("tools"):
        request["tools"] = "as before"
    entry = {
        "run_id": run_id,
        "call": call.number,
        "request": request,
        "messages_as_before": same,
        "messages": messages[same:],
        "reply": {"text": call.text, "tool_calls": call.tool_calls},
        "asked_model": call.asked_model,
        "model": call.model,
        "status": call.status,
        "finish_reason": call.finish_reason,
        "usage": call.usage,
        "seconds": round(call.seconds, 3),
        "held_seconds": round(call.held_seconds, 3),
        "error": call.error,
    }
    named: dict[str, Any] = json.loads(DATA_URL.sub(_name_media, json.dumps(entry)))
    return named


def _name_media(match: re.Match[str]) -> str:
    digest = hashlib.sha256(match[2].encode()).hexdigest()[:16]
    return f"data:{match[1]};base64,[{len(match[2])} characters, sha256 {digest}]"


class _Reply:
    """Reads a reply while it passes: model, text, tool calls, usage, how it ended."""

    def __init__(self, call: Call, model: str):
        self.call = call
        self.model = model
        self.done = False
        self._tools: dict[int, dict[str, str]] = {}

    def read(self, chunk: dict[str, Any]) -> None:
        call = self.call
        if chunk.get("model"):
            call.model = call.model or str(chunk["model"])
            if not is_model(str(chunk["model"]), self.model):
                # Also when only a later chunk names another model.
                call.model = str(chunk["model"])
        if isinstance(chunk.get("usage"), dict):
            # The same usage can come twice. The last one counts, never the sum.
            call.usage = read_usage(chunk["usage"])
        for choice in chunk.get("choices") or []:
            piece = choice.get("delta") or choice.get("message") or {}
            call.text += piece.get("content") or ""
            for position, part in enumerate(piece.get("tool_calls") or []):
                tool = self._tools.setdefault(
                    part.get("index", position), {"name": "", "arguments": ""}
                )
                function = part.get("function") or {}
                tool["name"] += function.get("name") or ""
                tool["arguments"] += function.get("arguments") or ""
            if choice.get("finish_reason"):
                call.finish_reason = choice["finish_reason"]
        call.tool_calls = [self._tools[index] for index in sorted(self._tools)]


class _Handler(BaseHTTPRequestHandler):
    owner: Recorder
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing about a request is printed."""

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        found = _RUN_PATH.match(self.path)
        if not found or found[2] != ROUTE:
            self._refuse(404, "Only the chat completions route is recorded.")
            return
        run_id = unquote(found[1])
        try:
            request = json.loads(body)
        except ValueError:
            self._refuse(400, "The request is not JSON.")
            return
        asked = time.monotonic()  # what it waits from here on is not the arm's time
        call = self.owner.begin(run_id, request)
        if call is None:
            self._refuse(HALTED_STATUS, "The benchmark has stopped or the run is over.")
            return
        started = asked
        try:
            with self.owner._slot():
                started = time.monotonic()
                self._relay(run_id, call)
        except (BrokenPipeError, ConnectionResetError):
            # The arm hung up, for example at its deadline. One that has read the end
            # of the reply also closes, before our last bytes are out.
            if call.finish_reason is None:
                call.error = call.error or "arm_hung_up"
        except Exception:
            # A fault of the relay itself must not become a wrong verdict of an arm.
            call.error = "recorder_crash"
            self.owner.halt("recorder_crash")
            raise
        finally:
            call.held_seconds = started - asked
            call.seconds = time.monotonic() - started
            self.owner.finish(run_id, call)

    def _relay(self, run_id: str, call: Call) -> None:
        owner = self.owner
        tape = owner._tapes.get(run_id)
        if owner.halted or tape is None or tape.closed:
            # It waited for its turn, and meanwhile there was nobody left to ask for.
            call.error = "halted" if owner.halted else "run_over"
            self._refuse(HALTED_STATUS, "The benchmark has stopped or the run is over.")
            return
        try:
            with owner.send(run_id, call.request) as upstream:
                call.status = upstream.status_code
                if owner.too_busy(upstream.status_code):
                    owner.halt("upstream_503")
                if upstream.status_code != 200:
                    self._pass_error(call, upstream)
                elif "text/event-stream" in upstream.headers.get("content-type", ""):
                    self._pass_stream(call, upstream)
                else:
                    self._pass_whole(call, upstream)
        except httpx.TimeoutException:
            self._lost(call, "timed_out")
        except (httpx.LocalProtocolError, httpx.UnsupportedProtocol):
            # Our own request is broken. It would be so every time.
            raise
        except httpx.TransportError:
            self._lost(call, "cut_off" if call.status else "no_connection")

    def _lost(self, call: Call, code: str) -> None:
        """Upstream is gone. Before the first byte that is a 502, later a cut stream."""
        call.error = code
        if getattr(self, "_streaming", False):
            self.close_connection = True
            self.connection.close()
        else:
            self._refuse(502, "The model could not be reached.")

    def _pass_error(self, call: Call, upstream: httpx.Response) -> None:
        body = upstream.read()
        call.error = f"status_{upstream.status_code}"
        if upstream.status_code in (401, 402, 403, 404):
            # No key, no money, no right or no such model: every further run would end
            # the same.
            self.owner.halt(f"upstream_{upstream.status_code}")
        extra = {}
        if retry_after := upstream.headers.get("retry-after"):
            extra["retry-after"] = retry_after
        kind = upstream.headers.get("content-type", "application/json")
        self._answer(upstream.status_code, kind, body, extra)

    def _pass_whole(self, call: Call, upstream: httpx.Response) -> None:
        body = upstream.read()
        try:
            chunk = json.loads(body)
        except ValueError:
            chunk = {}
        _Reply(call, self.owner.model).read(chunk)
        if self._wrong_model(call):
            return
        self._answer(200, "application/json", body)

    def _pass_stream(self, call: Call, upstream: httpx.Response) -> None:
        """Nothing reaches the arm before the reply has named the right model."""
        reply = _Reply(call, self.owner.model)
        waiting: list[bytes] = []
        self._streaming = False
        for line in _lines(upstream):
            if line.startswith(b"data:"):
                data = line[5:].strip()
                if data == b"[DONE]":
                    reply.done = True
                elif data:
                    try:
                        reply.read(json.loads(data))
                    except ValueError:
                        pass
            if call.model is not None and not is_model(call.model, reply.model):
                break
            if call.model is None:
                waiting.append(line)
                continue
            if not self._streaming:
                self._streaming = True
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()
                for held in waiting:
                    self._chunk(held)
            self._chunk(line)
        if call.model is None and not call.text and not call.tool_calls:
            # Nothing came at all. That is a broken connection, not another model.
            call.error = "empty_stream"
            self._refuse(502, "The model sent nothing.")
            return
        if self._wrong_model(call):
            return
        if not reply.done and call.finish_reason is None:
            self._lost(call, "cut_off")
            return
        self.wfile.write(b"0\r\n\r\n")
        self._streaming = False

    def _wrong_model(self, call: Call) -> bool:
        if is_model(call.model, self.owner.model):
            return False
        call.error = "wrong_model"
        self.owner.halt("wrong_model")
        if getattr(self, "_streaming", False):
            self.close_connection = True
            self.connection.close()
        else:
            self._refuse(HALTED_STATUS, "Another model answered.")
        return True

    # ── Writing ──

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def _refuse(self, status: int, text: str) -> None:
        body = json.dumps({"error": {"type": "agent_bench", "message": text}}).encode()
        self._answer(status, "application/json", body)

    def _answer(
        self,
        status: int,
        content_type: str,
        body: bytes,
        extra: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(body)))
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


def _lines(upstream: httpx.Response) -> Iterator[bytes]:
    """The stream line by line, each with its line end, unchanged."""
    rest = b""
    for piece in upstream.iter_raw():
        rest += piece
        *whole, rest = rest.split(b"\n")
        for line in whole:
            yield line + b"\n"
    if rest:
        yield rest
