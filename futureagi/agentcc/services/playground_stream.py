"""Server-sent event relay helpers for the gateway model playground.

Relays OpenAI-compatible chat completion streams from the gateway, preserving
both ``delta.content`` text fragments, the model's thinking and ``delta.tool_calls``
function-call fragments alongside guardrail headers, finish reason, usage, and metadata.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any


def sse(event: str, data: Mapping[str, Any]) -> str:
    """Format one Server-Sent Event frame."""
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def agentcc_headers(headers: Mapping[str, Any]) -> dict[str, str]:
    """Extract gateway guardrail and ``x-agentcc-*`` response headers."""
    return {
        str(key): str(value)
        for key, value in dict(headers).items()
        if "guardrail" in str(key).lower() or "x-agentcc" in str(key).lower()
    }


def _is_guardrail_block(status_code: int, body: object) -> bool:
    if status_code == 446:
        return True
    if status_code != 403 or not isinstance(body, Mapping):
        return False
    error = body.get("error")
    return isinstance(error, Mapping) and error.get("type") == "guardrail_error"


def _playground_outcome(
    status_code: int, headers: Mapping[str, Any], body: object = None
) -> dict[str, Any]:
    guardrail_headers = agentcc_headers(headers)
    triggered = any(
        k.lower() == "x-agentcc-guardrail-triggered" and v.lower() == "true"
        for k, v in guardrail_headers.items()
    )
    blocked = _is_guardrail_block(status_code, body)
    warned = status_code == 246 or (triggered and not blocked and status_code < 400)
    return {
        "status_code": status_code,
        "guardrail_headers": guardrail_headers,
        "blocked": blocked,
        "warned": warned,
    }


def _json_body(response: Any) -> dict[str, Any]:
    raw = response.read()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"data": parsed}
    except ValueError:
        text = (
            raw.decode("utf-8", "replace")
            if isinstance(raw, (bytes, bytearray))
            else str(raw)
        )
        return {"error": {"message": text[:500]}}


def _error_message(error: Any) -> str:
    if isinstance(error, Mapping):
        return str(error.get("message") or error.get("type") or "The gateway failed.")
    return str(error or "The gateway failed.")


def iter_sse_chunks(response: Any) -> Iterator[dict[str, Any]]:
    """Yield parsed JSON payloads from an OpenAI-style SSE response up to ``[DONE]``."""
    for raw_line in response.iter_lines():
        line = (
            raw_line.decode("utf-8", "replace")
            if isinstance(raw_line, (bytes, bytearray))
            else str(raw_line)
        )
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            return
        try:
            parsed = json.loads(payload)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            yield parsed


def relay_chat_stream(response: Any, model: str) -> Iterator[str]:
    """Relay a gateway chat completion response into playground SSE frames.

    Preserves ``delta.content`` and ``delta.tool_calls`` on ``event: delta``
    frames so tool-calling playground sessions can assemble streamed arguments.
    A model's thinking comes as ``reasoning``, whichever of its two fields the
    provider uses: a model can think for minutes before it answers.
    """
    content_type = str(response.headers.get("content-type", "")).lower()
    streamed = "text/event-stream" in content_type
    if not (200 <= response.status_code < 300) or not streamed:
        body = _json_body(response)
        outcome = {
            **_playground_outcome(response.status_code, response.headers, body=body),
            "model": model,
        }
        yield sse("result", {**outcome, "body": body})
        return

    base_outcome = {
        **_playground_outcome(response.status_code, response.headers),
        "model": model,
    }

    yield sse("meta", base_outcome)
    usage: dict[str, Any] = {}
    metadata: dict[str, Any] = {}
    finish: str | None = None

    for chunk in iter_sse_chunks(response):
        if chunk.get("error"):
            yield sse("error", {"message": _error_message(chunk["error"])})
            return
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, Mapping):
                continue
            delta = choice.get("delta") or {}
            if isinstance(delta, Mapping):
                content = delta.get("content")
                tool_calls = delta.get("tool_calls")
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if content or tool_calls or reasoning:
                    event_payload: dict[str, Any] = {}
                    if reasoning:
                        event_payload["reasoning"] = reasoning
                    if content:
                        event_payload["content"] = content
                    if tool_calls:
                        event_payload["tool_calls"] = tool_calls
                    yield sse("delta", event_payload)
            finish = choice.get("finish_reason") or finish
        if isinstance(chunk.get("usage"), Mapping):
            usage = dict(chunk["usage"])
        if isinstance(chunk.get("agentcc_metadata"), Mapping):
            metadata = dict(chunk["agentcc_metadata"])

    yield sse(
        "done",
        {
            **base_outcome,
            "usage": usage,
            "agentcc_metadata": metadata,
            "finish_reason": finish,
        },
    )


def accumulate_tool_calls(
    delta_payloads: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Assemble streamed ``tool_calls`` deltas into ordered tool-call objects."""
    by_index: dict[int, dict[str, Any]] = {}
    for payload in delta_payloads:
        calls = payload.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for pos, fragment in enumerate(calls):
            if not isinstance(fragment, Mapping):
                continue
            idx = int(fragment.get("index", pos))
            entry = by_index.setdefault(
                idx,
                {
                    "id": "",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                },
            )
            if fragment.get("id"):
                entry["id"] = str(fragment["id"])
            if fragment.get("type"):
                entry["type"] = str(fragment["type"])
            fn = fragment.get("function")
            if isinstance(fn, Mapping):
                if fn.get("name"):
                    entry["function"]["name"] += str(fn["name"])
                if fn.get("arguments"):
                    entry["function"]["arguments"] += str(fn["arguments"])
    return [by_index[idx] for idx in sorted(by_index)]
