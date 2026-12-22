"""Check a chat endpoint before it is connected: two turns in one conversation.

Turn 1 states a reference code and turn 2 asks for it back. The check passes when the second
reply holds the code, or when the agent echoes the same conversation or session id on both
turns. It also reports what the connection can do: start, one turn, multi-turn, streaming and
cancel. This mirrors agent-learning-kit's `chat_continuity.check_session_continuity`, which the
hosted harness runs against the same config.

Every connection goes through `tfc.utils.ssrf_httpx`'s pinned clients, so the check never
reaches a private or internal address.
"""

from __future__ import annotations

import json
import queue
import re
import secrets
import time
from collections.abc import Callable, Mapping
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
TURN_TIMEOUT_SECONDS = 20.0
MAX_REPLY_BYTES = 1024 * 1024
OK, FAILED, NOT_SUPPORTED, NOT_CHECKED = "ok", "failed", "not_supported", "not_checked"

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
    def __init__(
        self, message: str, *, connection: bool = False, timeout: bool = False
    ):
        super().__init__(message)
        self.connection = connection
        self.timeout = timeout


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


def _allow_private() -> bool:
    return bool(getattr(settings, "CHAT_ENDPOINT_CHECK_ALLOW_PRIVATE", False))


def _client():
    from tfc.utils.ssrf_httpx import pinned_client

    return pinned_client(allow_private=_allow_private(), timeout=TURN_TIMEOUT_SECONDS)


def _headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _connection_error(exc: Exception) -> TurnFailed:
    import httpx

    from tfc.utils.ssrf_guard import SsrfBlocked

    if isinstance(exc, SsrfBlocked):
        return TurnFailed(
            "this address can't be reached from Future AGI", connection=True
        )
    if isinstance(exc, httpx.TimeoutException):
        return TurnFailed(
            "the agent did not finish its reply in time", connection=True, timeout=True
        )
    return TurnFailed(
        f"could not reach the agent ({type(exc).__name__})", connection=True
    )


class _HttpConversation:
    """HTTP or SSE: each turn is its own request; the conversation is the history or an id."""

    def __init__(self, config: Mapping[str, Any], api_key: str):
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
        try:
            if self.transport == "sse":
                return self._stream(body)
            response = self.client.post(
                str(config["url"]), json=body, headers=_headers(self.api_key)
            )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise _connection_error(exc) from exc
        if response.status_code >= 400:
            raise TurnFailed(f"the agent answered HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            payload = response.text
        return {
            "text": _reply_text(
                payload, str(config.get("response_path") or ""), template is None
            ),
            "session_id": _session_of(payload),
            "frames": 1,
        }

    def _stream(self, body: Any) -> dict[str, Any]:
        reader = StreamReader(self.config.get("sse") or {})
        headers = {**_headers(self.api_key), "Accept": "text/event-stream"}
        deadline = time.monotonic() + TURN_TIMEOUT_SECONDS
        with self.client.stream(
            "POST", str(self.config["url"]), json=body, headers=headers
        ) as response:
            if response.status_code >= 400:
                raise TurnFailed(f"the agent answered HTTP {response.status_code}")
            event, data_lines, received = "message", [], 0
            for line in response.iter_lines():
                received += len(line)
                if received > MAX_REPLY_BYTES or time.monotonic() > deadline:
                    raise TurnFailed(
                        "the agent did not finish its reply in time", timeout=True
                    )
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
                    if reader.accept(data, event):
                        return {
                            "text": reader.text,
                            "session_id": None,
                            "frames": reader.frames,
                        }
                    event, data_lines = "message", []
        raise TurnFailed("the stream ended before its completion event")

    def close(self) -> str:
        self.client.close()
        return NOT_SUPPORTED


class _WebSocketConversation:
    """One socket for the whole conversation, in the agent's own frame format."""

    def __init__(self, config: Mapping[str, Any], api_key: str):
        self.config = config
        self.api_key = api_key
        self.client = _client()
        self._context: Any = None
        self.session: Any = None
        self.session_id: str | None = None

    def _open(self):
        from httpx_ws import connect_ws

        url = str(self.config["url"])
        http_url = "https" + url[3:] if url.startswith("wss") else "http" + url[2:]
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        self._context = connect_ws(http_url, self.client, headers=headers)
        self.session = self._context.__enter__()

    def turn(self, context: dict[str, Any]) -> dict[str, Any]:
        config = self.config
        template = config.get("request_template")
        try:
            if self.session is None:
                self._open()
            context = {**context, "session_id": self.session_id or ""}
            body = (
                render(template, context)
                if template is not None
                else {
                    "thread_id": context["thread_id"],
                    "messages": context["messages"],
                    "new_message": context["new_message"],
                }
            )
            self.session.send_text(body if isinstance(body, str) else json.dumps(body))
            return self._read()
        except TurnFailed:
            raise
        except Exception as exc:  # noqa: BLE001 - any socket failure is this turn's result
            raise _connection_error(exc) from exc

    def _read(self) -> dict[str, Any]:
        config = self.config
        rules = config.get("frames")
        reader = StreamReader(rules or {}, str(config.get("session_path") or ""))
        deadline = time.monotonic() + TURN_TIMEOUT_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TurnFailed(
                    "the agent did not finish its reply in time",
                    connection=True,
                    timeout=True,
                )
            try:
                raw = self.session.receive_text(timeout=remaining)
            except (queue.Empty, TimeoutError) as exc:
                raise TurnFailed(
                    "the agent did not finish its reply in time",
                    connection=True,
                    timeout=True,
                ) from exc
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

    def close(self) -> str:
        try:
            if self._context is not None:
                self._context.__exit__(None, None, None)
            return OK
        except Exception:  # noqa: BLE001 - reported, never raised
            return FAILED
        finally:
            self.session = None
            self.client.close()


def _conversation(config: Mapping[str, Any], api_key: str):
    if chat_transport_of(config) == "websocket":
        return _WebSocketConversation(config, api_key)
    return _HttpConversation(config, api_key)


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
        }
    return reply, {
        "success": bool(str(reply.get("text") or "").strip()),
        "latency_ms": round((time.monotonic() - started) * 1000, 1),
        "error": None
        if str(reply.get("text") or "").strip()
        else "the agent sent an empty reply",
        "timeout": False,
        "connection_error": False,
    }


def check_chat_endpoint(
    config: Mapping[str, Any],
    *,
    api_key: str = "",
    conversation_factory: Callable[[Mapping[str, Any], str], Any] | None = None,
) -> dict[str, Any]:
    """Run the two-turn check on a chat endpoint config (url, model, transport and mapping)."""
    transport = chat_transport_of(config)
    code = f"FAGI-{secrets.token_hex(3).upper()}"
    thread = f"continuity-{secrets.token_hex(6)}"
    conversation = (conversation_factory or _conversation)(config, api_key)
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
    return {
        "passed": method is not None,
        "method": method,
        "transport": transport,
        "turns": turns,
        "capabilities": {
            "start": OK
            if turn_1["success"] or not turn_1["connection_error"]
            else FAILED,
            "one_turn": OK if turn_1["success"] else FAILED,
            "multi_turn": OK if method else FAILED if len(turns) > 1 else NOT_CHECKED,
            "streaming": (OK if turn_1["success"] else FAILED)
            if streams
            else NOT_SUPPORTED,
            "cancel": cancel,
        },
    }
