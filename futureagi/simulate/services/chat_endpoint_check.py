"""Check a chat endpoint before it is connected: two turns in one conversation.

Turn 1 states a reference code and turn 2 asks for it back. The check passes when the second
reply holds the code, or when the agent echoes the same conversation or session id on both
turns. It also reports what the connection can do: start, one turn, multi-turn, streaming and
cancel. This mirrors agent-learning-kit's `chat_continuity.check_session_continuity`, which the
hosted harness runs against the same config.

Every connection goes through `tfc.utils.ssrf_httpx`'s pinned clients, so the check never
reaches a private or internal address. The check runs inside a web request, so each turn is
bounded twice: it ends `TURN_TIMEOUT_SECONDS` after it started however slowly the agent drips
its reply, and it reads at most `MAX_REPLY_BYTES`. Every transport reads its reply chunk by
chunk (or frame by frame) and checks both limits on each one, newline or not.
"""

from __future__ import annotations

import codecs
import contextlib
import functools
import json
import queue
import re
import secrets
import socket
import threading
import time
import zlib
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from django.conf import settings

from simulate.services.connected_agent_config import chat_transport_of

FACT_PROMPT = (
    "Please remember this reference code for later in our conversation: {code}. "
    "Reply with a short confirmation."
)
RECALL_PROMPT = (
    "What was the reference code I gave you earlier? Reply with the code only."
)
# The whole of one turn: request, wait and every byte of the reply.
TURN_TIMEOUT_SECONDS = 20.0
CONNECT_TIMEOUT_SECONDS = 10.0
# One turn's reply, all chunks or frames together (decompressed). On a WebSocket it is counted
# on the wire as the socket is read: httpx-ws itself puts no limit on a message (its
# `max_message_size_bytes` is only the size of each read) and would buffer one of any size.
MAX_REPLY_BYTES = 1024 * 1024
OK, FAILED, NOT_SUPPORTED, NOT_CHECKED = "ok", "failed", "not_supported", "not_checked"
TIMED_OUT = "the agent did not finish its reply in time"
TOO_LARGE = f"the agent's reply is larger than {MAX_REPLY_BYTES // 1024 // 1024} MiB"
WEBSOCKET_UNAVAILABLE = "WebSocket check isn't available in this build"

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_WHOLE = re.compile(r"^\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$")
_MISSING = object()
_SESSION_KEYS = (
    "session_id",
    "conversation_id",
    "thread_id",
    "sessionId",
    "conversationId",
)


class TurnFailed(Exception):
    """One turn's failure. `connection` only when the agent was never reached (a connect
    error, a connect timeout or a refused address); `unavailable` when this build can't run
    the check at all."""

    def __init__(
        self,
        message: str,
        *,
        connection: bool = False,
        timeout: bool = False,
        unavailable: bool = False,
    ):
        super().__init__(message)
        self.connection = connection
        self.timeout = timeout
        self.unavailable = unavailable


def render(template: Any, context: Mapping[str, Any]) -> Any:
    """``{{name}}`` placeholders: a whole-string one keeps the value's JSON type."""
    if isinstance(template, Mapping):
        return {str(key): render(value, context) for key, value in template.items()}
    if isinstance(template, list):
        return [render(value, context) for value in template]
    if not isinstance(template, str):
        return template
    whole = _WHOLE.fullmatch(template)
    if whole:
        return context.get(whole.group(1), "")

    def piece(match: re.Match[str]) -> str:
        value = context.get(match.group(1), "")
        if isinstance(value, (Mapping, list)):
            return json.dumps(value, separators=(",", ":"))
        return str(value)

    return _PLACEHOLDER.sub(piece, template)


def select(value: Any, path: str) -> Any:
    current = value
    for segment in [
        part for part in path.removeprefix("$").strip(".").split(".") if part
    ]:
        if isinstance(current, Mapping) and segment in current:
            current = current[segment]
        elif isinstance(current, list):
            try:
                current = current[int(segment)]
            except (ValueError, IndexError):
                return _MISSING
        else:
            return _MISSING
    return current


def _matches(envelope: Mapping[str, Any], rule: Any) -> bool:
    if not isinstance(rule, Mapping):
        return False
    actual = select(envelope, str(rule.get("path") or ""))
    return actual is not _MISSING and any(
        type(actual) is type(expected) and actual == expected
        for expected in rule.get("values") or []
    )


class StreamReader:
    """Assemble a reply from frames with completion, failure and text rules."""

    def __init__(self, rules: Mapping[str, Any], session_path: str = ""):
        self.rules = rules
        self.session_path = session_path
        self.text = ""
        self.frames = 0
        self.session_id: str | None = None

    def accept(self, data: Any, event: str = "message") -> bool:
        """Take one frame; True once the reply is complete."""
        self.frames += 1
        envelope = {"event": event, "data": data, "id": None}
        if self.session_path:
            found = select(envelope, self.session_path)
            if isinstance(found, (str, int)) and str(found):
                self.session_id = str(found)
        if _matches(envelope, self.rules.get("failure")):
            message = select(envelope, "data.message")
            raise TurnFailed(
                message if isinstance(message, str) else "the agent reported a failure"
            )
        for rule in self.rules.get("text") or []:
            if rule.get("when") is not None and not _matches(envelope, rule["when"]):
                continue
            value = select(envelope, rule["path"])
            if isinstance(value, str):
                self.text = self.text + value if rule["mode"] == "delta" else value
                break
        return _matches(envelope, self.rules.get("completion"))


def _reply_text(payload: Any, response_path: str, protocol_openai: bool) -> str:
    if response_path:
        value = select(payload, response_path)
        if value is _MISSING:
            raise TurnFailed(f"the reply has nothing at {response_path}")
        return value if isinstance(value, str) else json.dumps(value)
    if protocol_openai and isinstance(payload, Mapping):
        value = select(payload, "choices.0.message.content")
        if isinstance(value, str):
            return value
    if isinstance(payload, Mapping):
        for key in ("content", "message", "text", "reply", "output", "response"):
            if isinstance(payload.get(key), str):
                return str(payload[key])
    return payload if isinstance(payload, str) else json.dumps(payload)


def _session_of(payload: Any) -> str | None:
    if isinstance(payload, Mapping):
        for key in _SESSION_KEYS:
            value = payload.get(key)
            if isinstance(value, (str, int)) and str(value):
                return str(value)
    return None


def alk_request_frame(
    context: Mapping[str, Any], system_prompt: str = ""
) -> dict[str, Any]:
    """The frame agent-learning-kit sends a WebSocket agent with no request template
    (`WebSocketAgentWrapper._request_payload`, protocol ``fi.alk``), for this check's turn:
    no scenario, persona or tools, and the target's system prompt first when it has one."""
    messages = list(context["messages"])
    if system_prompt:
        messages = [{"role": "system", "content": system_prompt}, *messages]
    return {
        "thread_id": context["thread_id"],
        "execution_id": context["execution_id"],
        "turn_index": context["turn_index"],
        "scenario_name": None,
        "persona": None,
        "situation": None,
        "expected_outcome": None,
        "messages": messages,
        "new_message": context["new_message"],
        "tools": [],
        "metadata": {},
    }


def _allow_private() -> bool:
    return bool(getattr(settings, "CHAT_ENDPOINT_CHECK_ALLOW_PRIVATE", False))


def _client():
    from tfc.utils.ssrf_httpx import pinned_client

    return pinned_client(allow_private=_allow_private(), timeout=_turn_timeout())


def _turn_timeout(deadline: float | None = None):
    """httpx's per-operation timeout, never longer than what is left of the turn."""
    import httpx

    left = TURN_TIMEOUT_SECONDS
    if deadline is not None:
        left = max(0.001, deadline - time.monotonic())
    return httpx.Timeout(left, connect=min(CONNECT_TIMEOUT_SECONDS, left))


def _headers(api_key: str) -> dict[str, str]:
    # Uncompressed, please; a gzip or deflate reply is still read, with the same budget.
    headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _connection_error(exc: Exception) -> TurnFailed:
    """A transport error as this turn's result. Only a refused address, a connect error or a
    connect timeout means the agent was never reached; any other timeout or error came after
    it answered."""
    import httpx

    from tfc.utils.ssrf_guard import SsrfBlocked

    if isinstance(exc, SsrfBlocked):
        return TurnFailed(
            "this address can't be reached from Future AGI", connection=True
        )
    if isinstance(exc, httpx.ConnectTimeout):
        return TurnFailed(
            "the agent did not accept the connection in time",
            connection=True,
            timeout=True,
        )
    if isinstance(exc, httpx.ConnectError):
        return TurnFailed(
            f"could not reach the agent ({type(exc).__name__})", connection=True
        )
    if isinstance(exc, (httpx.TimeoutException, TimeoutError, queue.Empty)):
        return TurnFailed(TIMED_OUT, timeout=True)
    return TurnFailed(f"the connection to the agent failed ({type(exc).__name__})")


class _Limits:
    """One turn's deadline and byte budget, checked on every chunk or frame."""

    def __init__(self) -> None:
        self.deadline = time.monotonic() + TURN_TIMEOUT_SECONDS
        self.received = 0

    def left(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TurnFailed(TIMED_OUT, timeout=True)
        return left

    def take(self, size: int) -> None:
        self.received += size
        if self.received > MAX_REPLY_BYTES:
            raise TurnFailed(TOO_LARGE)
        self.left()


def _body_chunks(response, limits: _Limits) -> Iterator[bytes]:
    """The reply body as it arrives, decompressed here with a bounded output so the byte
    budget counts what the agent's reply really is."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding in ("", "identity"):
        inflate = None
    elif encoding in ("gzip", "x-gzip", "deflate"):
        inflate = zlib.decompressobj(
            zlib.MAX_WBITS | (16 if encoding != "deflate" else 0)
        )
    else:
        raise TurnFailed(f"the agent's reply uses an unsupported encoding ({encoding})")
    for raw in response.iter_raw():
        limits.left()
        if inflate is None:
            chunk = raw
        else:
            try:
                chunk = inflate.decompress(raw, MAX_REPLY_BYTES - limits.received + 1)
            except zlib.error as exc:
                raise TurnFailed("the agent's compressed reply is invalid") from exc
            if inflate.unconsumed_tail:
                raise TurnFailed(TOO_LARGE)
        limits.take(len(chunk))
        if chunk:
            yield chunk


def _sse_events(chunks: Iterator[bytes]) -> Iterator[tuple[str, Any]]:
    """Server-sent events from raw chunks; a line is parsed once it is complete, while the
    chunks themselves are limited by `_body_chunks`."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending, event, data_lines = "", "message", []
    for chunk in chunks:
        pending += decoder.decode(chunk)
        lines = re.split(r"\r\n|\r|\n", pending)
        pending = lines.pop()
        for line in lines:
            if line.startswith("event:"):
                event = line[6:].strip() or "message"
            elif line.startswith("data:"):
                data_lines.append(line[5:].removeprefix(" "))
            elif not line and data_lines:
                raw = "\n".join(data_lines)
                try:
                    data: Any = json.loads(raw)
                except ValueError:
                    data = raw
                yield event, data
                event, data_lines = "message", []


class _HttpConversation:
    """HTTP or SSE: each turn is its own request; the conversation is the history or an id."""

    def __init__(
        self, config: Mapping[str, Any], api_key: str, system_prompt: str = ""
    ):
        self.config = config
        self.api_key = api_key
        self.transport = chat_transport_of(config)
        self.client = _client()

    def turn(self, context: dict[str, Any]) -> dict[str, Any]:
        import httpx

        config = self.config
        template = config.get("request_template")
        if template is not None:
            body = render(template, context)
        else:
            body = {"messages": context["messages"]}
            if config.get("model"):
                body["model"] = config["model"]
        headers = _headers(self.api_key)
        if self.transport == "sse":
            headers["Accept"] = "text/event-stream"
        limits = _Limits()
        try:
            with self.client.stream(
                "POST",
                str(config["url"]),
                json=body,
                headers=headers,
                timeout=_turn_timeout(limits.deadline),
            ) as response:
                if response.status_code >= 400:
                    raise TurnFailed(f"the agent answered HTTP {response.status_code}")
                chunks = _body_chunks(response, limits)
                if self.transport == "sse":
                    return self._stream(chunks)
                payload_bytes = b"".join(chunks)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise _connection_error(exc) from exc
        text = payload_bytes.decode("utf-8", errors="replace")
        try:
            payload: Any = json.loads(text)
        except ValueError:
            payload = text
        return {
            "text": _reply_text(
                payload, str(config.get("response_path") or ""), template is None
            ),
            "session_id": _session_of(payload),
            "frames": 1,
        }

    def _stream(self, chunks: Iterator[bytes]) -> dict[str, Any]:
        reader = StreamReader(self.config.get("sse") or {})
        for event, data in _sse_events(chunks):
            if reader.accept(data, event):
                return {
                    "text": reader.text,
                    "session_id": None,
                    "frames": reader.frames,
                }
        raise TurnFailed("the stream ended before its completion event")

    def close(self) -> str:
        self.client.close()
        return NOT_SUPPORTED


class _DrainedStream:
    """A socket closed only after its reader has let go of it. httpx-ws closes it under its
    reader thread; over TLS that thread then reads whichever connection reuses the descriptor,
    which broke the next turn's handshake."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._reading = threading.Lock()

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        with self._reading:
            data: bytes = self._stream.read(max_bytes, timeout)
            return data

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, timeout)

    def close(self) -> None:
        raw = self._stream.get_extra_info("socket")
        if raw is not None:
            with contextlib.suppress(OSError):
                raw.shutdown(socket.SHUT_RDWR)
        with self._reading:
            self._stream.close()


@functools.cache
def _capped_session_class():
    """httpx-ws's session, counting what its reader takes off the socket during a turn and
    ending the socket once that passes `MAX_REPLY_BYTES`, before a message is assembled."""
    from httpx_ws._api import EndOfStream, WebSocketSession

    class CappedSession(WebSocketSession):
        wire_bytes = 0
        over_cap = False

        def __init__(self, stream: Any, **options: Any) -> None:
            super().__init__(_DrainedStream(stream), **options)  # type: ignore[arg-type]

        def _read_stream(self, max_bytes: int) -> bytes:
            data: bytes = super()._read_stream(max_bytes)
            self.wire_bytes += len(data)
            if self.wire_bytes > MAX_REPLY_BYTES:
                self.over_cap = True
                raise EndOfStream()
            return data

    return CappedSession


class _WebSocketConversation:
    """A WebSocket agent. In the agent's own frame format (a request template) one socket
    stays open for the whole conversation; in the platform's format each turn opens its own,
    as agent-learning-kit's `WebSocketAgentWrapper` does for each."""

    def __init__(
        self, config: Mapping[str, Any], api_key: str, system_prompt: str = ""
    ):
        self.config = config
        self.api_key = api_key
        self.system_prompt = system_prompt
        self.persistent = config.get("request_template") is not None
        self.client = _client()
        self._context: Any = None
        self.session: Any = None
        self.session_id: str | None = None

    def _open(self, limits: _Limits) -> None:
        try:
            from httpx_ws import connect_ws
        except ImportError as exc:
            raise TurnFailed(WEBSOCKET_UNAVAILABLE, unavailable=True) from exc

        url = str(self.config["url"])
        http_url = "https" + url[3:] if url.startswith("wss") else "http" + url[2:]
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        self._context = connect_ws(
            http_url,
            self.client,
            headers=headers,
            session_class=_capped_session_class(),
            timeout=_turn_timeout(limits.deadline),
        )
        self.session = self._context.__enter__()

    def _socket_errors(self) -> tuple[type[BaseException], ...]:
        import httpx

        errors: tuple[type[BaseException], ...] = (
            httpx.HTTPError,
            OSError,
            ValueError,
            queue.Empty,
        )
        try:
            from httpx_ws import HTTPXWSException
        except ImportError:
            return errors
        return (*errors, HTTPXWSException)

    def turn(self, context: dict[str, Any]) -> dict[str, Any]:
        config = self.config
        template = config.get("request_template")
        limits = _Limits()
        try:
            if self.session is None:
                self._open(limits)
            self.session.wire_bytes = 0
            context = {**context, "session_id": self.session_id or ""}
            body = (
                render(template, context)
                if template is not None
                else alk_request_frame(context, self.system_prompt)
            )
            self.session.send_text(
                body if isinstance(body, str) else json.dumps(body, default=str)
            )
            reply = self._read(limits)
        except TurnFailed:
            self._shut()
            raise
        except self._socket_errors() as exc:
            over_cap = getattr(self.session, "over_cap", False)
            self._shut()
            if over_cap:
                raise TurnFailed(TOO_LARGE) from exc
            raise self._socket_error(exc) from exc
        if not self.persistent:
            self._shut()
        return reply

    def _socket_error(self, exc: BaseException) -> TurnFailed:
        try:
            from httpx_ws import WebSocketUpgradeError
        except ImportError:
            pass
        else:
            if isinstance(exc, WebSocketUpgradeError):
                # The socket never opened, so the conversation could not start.
                status = getattr(exc.response, "status_code", None)
                return TurnFailed(
                    f"the agent refused the WebSocket (HTTP {status})",
                    connection=True,
                )
        if isinstance(exc, Exception):
            return _connection_error(exc)
        return TurnFailed(f"the connection to the agent failed ({type(exc).__name__})")

    def _read(self, limits: _Limits) -> dict[str, Any]:
        config = self.config
        rules = config.get("frames")
        reader = StreamReader(rules or {}, str(config.get("session_path") or ""))
        while True:
            try:
                raw = self.session.receive_text(timeout=limits.left())
            except (queue.Empty, TimeoutError) as exc:
                raise TurnFailed(TIMED_OUT, timeout=True) from exc
            limits.take(len(raw.encode("utf-8")))
            try:
                data: Any = json.loads(raw)
            except ValueError:
                data = raw
            if rules:
                done = reader.accept(data)
                if reader.session_id:
                    self.session_id = reader.session_id
                if done:
                    return {
                        "text": reader.text,
                        "session_id": self.session_id,
                        "frames": reader.frames,
                    }
                continue
            if config.get("response_path"):
                found = select({"data": data}, str(config["response_path"]))
                if found is _MISSING or found is None:
                    continue
                text = found if isinstance(found, str) else json.dumps(found)
            else:
                text = _reply_text(data, "", False)
            return {"text": text, "session_id": _session_of(data), "frames": 1}

    def _shut(self) -> bool:
        """Close this conversation's socket; False when closing it failed."""
        context, self._context, self.session = self._context, None, None
        if context is None:
            return True
        try:
            context.__exit__(None, None, None)
        except self._socket_errors():
            return False
        return True

    def close(self) -> str:
        try:
            return OK if self._shut() else FAILED
        finally:
            self.client.close()


def _conversation(config: Mapping[str, Any], api_key: str, system_prompt: str = ""):
    if chat_transport_of(config) == "websocket":
        return _WebSocketConversation(config, api_key, system_prompt)
    return _HttpConversation(config, api_key, system_prompt)


def _run_turn(
    conversation, context: dict[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    started = time.monotonic()
    try:
        reply = conversation.turn(context)
    except TurnFailed as exc:
        return None, {
            "success": False,
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
            "error": str(exc),
            "timeout": exc.timeout,
            "connection_error": exc.connection,
            "unavailable": exc.unavailable,
        }
    return reply, {
        "success": bool(str(reply.get("text") or "").strip()),
        "latency_ms": round((time.monotonic() - started) * 1000, 1),
        "error": None
        if str(reply.get("text") or "").strip()
        else "the agent sent an empty reply",
        "timeout": False,
        "connection_error": False,
        "unavailable": False,
    }


def check_chat_endpoint(
    config: Mapping[str, Any],
    *,
    api_key: str = "",
    system_prompt: str = "",
    conversation_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the two-turn check on a chat endpoint config (url, model, transport and mapping).

    `system_prompt` is the target's prompt as the hosted run sends it: first in the
    platform's WebSocket frame, and ``{{system_prompt}}`` in a request template."""
    transport = chat_transport_of(config)
    code = f"FAGI-{secrets.token_hex(3).upper()}"
    thread = f"continuity-{secrets.token_hex(6)}"
    conversation = (conversation_factory or _conversation)(
        config, api_key, system_prompt
    )
    first = {"role": "user", "content": FACT_PROMPT.format(code=code)}
    context = {
        "thread_id": thread,
        "execution_id": thread,
        "turn_index": 0,
        "messages": [first],
        "new_message": first,
        "new_message_content": first["content"],
        "user_message": first["content"],
        "model": config.get("model") or "",
        "system_prompt": system_prompt,
    }
    turns, method = [], None
    reply_1, turn_1 = _run_turn(conversation, context)
    turns.append(turn_1)
    if reply_1 is not None and turn_1["success"]:
        second = {"role": "user", "content": RECALL_PROMPT}
        history = [first, {"role": "assistant", "content": reply_1["text"]}, second]
        reply_2, turn_2 = _run_turn(
            conversation,
            {
                **context,
                "turn_index": 1,
                "messages": history,
                "new_message": second,
                "new_message_content": second["content"],
                "user_message": second["content"],
            },
        )
        turns.append(turn_2)
        if reply_2 is not None and turn_2["success"]:
            if code.lower() in str(reply_2["text"]).lower():
                method = "recalled_fact"
            elif reply_1.get("session_id") and reply_1["session_id"] == reply_2.get(
                "session_id"
            ):
                method = "session_id"
    cancel = conversation.close()
    streams = transport == "sse" or bool(config.get("frames"))
    if turn_1["unavailable"]:
        capabilities = dict.fromkeys(
            ("start", "one_turn", "multi_turn", "streaming", "cancel"), NOT_CHECKED
        )
    else:
        capabilities = {
            "start": OK
            if turn_1["success"] or not turn_1["connection_error"]
            else FAILED,
            "one_turn": OK if turn_1["success"] else FAILED,
            "multi_turn": OK if method else FAILED if len(turns) > 1 else NOT_CHECKED,
            "streaming": (OK if turn_1["success"] else FAILED)
            if streams
            else NOT_SUPPORTED,
            "cancel": cancel,
        }
    return {
        "passed": method is not None,
        "method": method,
        "transport": transport,
        "turns": turns,
        "capabilities": capabilities,
    }
