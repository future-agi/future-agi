"""Capture the HTTP requests LiteLLM sends to Vertex AI, with no network.

Patches LiteLLM's own HTTP handlers (the sync and async ``post`` that the Vertex
Gemini handler uses) and the Vertex access-token lookup, so a test sees the
exact URL and JSON body LiteLLM would send.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import httpx
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler
from litellm.llms.vertex_ai.vertex_llm_base import VertexBase

HYDROGEN = "vertex_ai/gemini-4-hydrogen"
FLASH_3_7 = "vertex_ai/gemini-3.7-flash"
SYSTEM_TEXT = "You grade answers. Reply briefly."


def _response(text: str) -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": text}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 3,
            "candidatesTokenCount": 1,
            "totalTokenCount": 4,
        },
    }


class VertexWire:
    def __init__(self, text: str) -> None:
        self.text = text
        self.requests: list[dict[str, Any]] = []

    @property
    def generate(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if "generateContent" in r["url"]]

    @property
    def last(self) -> dict[str, Any]:
        assert self.generate, self.requests
        return self.generate[-1]


@contextmanager
def capture_vertex(text: str = "ok"):
    wire = VertexWire(text)

    def post(handler, url=None, *args, **kwargs):
        body = kwargs.get("json")
        if body is None and kwargs.get("data"):
            body = json.loads(kwargs["data"])
        wire.requests.append({"url": str(url), "body": body})
        return httpx.Response(
            200, json=_response(wire.text), request=httpx.Request("POST", str(url))
        )

    async def async_post(handler, url=None, *args, **kwargs):
        return post(handler, url, *args, **kwargs)

    def get(handler, url=None, *args, **kwargs):
        # LiteLLM lists existing context caches before creating one.
        wire.requests.append({"url": str(url), "body": None})
        return httpx.Response(200, json={}, request=httpx.Request("GET", str(url)))

    async def async_get(handler, url=None, *args, **kwargs):
        return get(handler, url, *args, **kwargs)

    def token(vertex, **kwargs):
        return "test-token", "test-project"

    async def async_token(vertex, **kwargs):
        return "test-token", "test-project"

    with (
        patch.object(HTTPHandler, "post", post),
        patch.object(AsyncHTTPHandler, "post", async_post),
        patch.object(HTTPHandler, "get", get),
        patch.object(AsyncHTTPHandler, "get", async_get),
        patch.object(VertexBase, "_ensure_access_token", token),
        patch.object(VertexBase, "_ensure_access_token_async", async_token),
    ):
        yield wire


def generation_config(body: dict[str, Any]) -> dict[str, Any]:
    return body.get("generationConfig") or body.get("generation_config") or {}


def system_text(body: dict[str, Any]) -> str:
    system = body.get("system_instruction") or body.get("systemInstruction") or {}
    return " ".join(part.get("text", "") for part in system.get("parts", []))


def assert_gemini4_request(request: dict[str, Any], level: str = "MEDIUM") -> None:
    """What Gemini 4 accepts, on the wire."""
    url, body = request["url"], request["body"]
    # Global endpoint, never a single region such as us-central1.
    assert url.startswith("https://aiplatform.googleapis.com/"), url
    assert "/locations/global/" in url, url
    # Served by Gemini 4 itself, not by a fallback model.
    assert "/models/gemini-4-" in url, url
    config = generation_config(body)
    thinking = config.get("thinkingConfig") or {}
    assert str(thinking.get("thinkingLevel", "")).upper() == level, body
    assert "thinkingBudget" not in thinking, body
    for key in (
        "frequency_penalty",
        "frequencyPenalty",
        "presence_penalty",
        "presencePenalty",
        "top_k",
        "topK",
    ):
        assert key not in config, body
    assert config.get("candidate_count", config.get("candidateCount", 1)) == 1, body
    assert "cachedContent" not in body and "cached_content" not in body, body
    assert body["contents"][-1]["role"] == "user", body


def assert_system_instruction(request: dict[str, Any], text: str = SYSTEM_TEXT) -> None:
    body = request["body"]
    assert text in system_text(body), body
    folded = json.dumps(body["contents"])
    assert text not in folded, body
