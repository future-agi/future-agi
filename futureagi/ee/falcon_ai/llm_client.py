import asyncio
import copy
import json
import os
import random
import re
from contextlib import aclosing
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog

from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
from agentic_eval.core.utils.reasoning_capabilities import (
    bedrock_claude_effort_for_model,
    claude_effort_for_model,
    is_openai_gpt5_chat_model,
    is_openai_reasoning_model,
    openai_chat_tool_route,
    parse_reasoning_effort,
    resolve_reasoning_effort_for_model,
)
from ee.falcon_ai._compat import dispatch_worker, mark_paid_dispatch
from ee.licensing.activation_client import (
    MAX_RETRY_AFTER_SECONDS,
    ManagedServiceError,
    parse_retry_after,
)

logger = structlog.get_logger(__name__)

# Status codes that are safe to retry (transient errors)
RETRYABLE_STATUS_CODES = {408, 409, 429, 500, 502, 503, 504}
# Managed transport wraps rate limits, server errors and connection failures.
RETRYABLE_MANAGED_CODES = {
    "RATE_LIMITED",
    "SERVICE_ERROR",
    "GATEWAY_TIMEOUT",
    "GATEWAY_UNREACHABLE",
    "INCOMPLETE_STREAM",
}
# Chat keeps its retries and its own ceiling on a 429's Retry-After.
CHAT_MAX_RETRY_AFTER_SECONDS = 30.0


def _outlasts_retry(retry_after: float | None) -> bool:
    """Whether an evaluation must give up on a rate limit instead of waiting.

    An evaluation has one recovery and never spends it before Retry-After: a
    retry sooner lands in the window that refused it. It waits out at most
    MAX_RETRY_AFTER_SECONDS (one gateway window); a longer hint fails the run
    now, with the recovery unspent, rather than after a doomed wait.
    """
    return retry_after is not None and retry_after > MAX_RETRY_AFTER_SECONDS


def _seconds_retry_after(value: str | None) -> float | None:
    """A Retry-After given as seconds, or None (chat ignores HTTP dates)."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _model_client_options():
    from ee.falcon_ai._compat import async_client_options

    # Preserve admission hooks and run ours after them, once HTTPX has
    # successfully built the request (including JSON and headers).
    options = async_client_options()
    hooks = options.setdefault("event_hooks", {})
    hooks.setdefault("request", []).append(_model_request_ready)
    return options


async def _model_request_ready(request):
    mark_paid_dispatch()


def _bedrock_request_ready(**kwargs):
    # Botocore fires this after request serialization and credential signing.
    mark_paid_dispatch()


def _inline_refs(schema, _defs=None, _depth=0):
    """Flatten $defs/$ref so Vertex AI accepts the schema; OpenAI/Anthropic tolerate.

    Sibling keys alongside $ref (e.g. description, default, title) are preserved
    and merged over the inlined target — JSON Schema 2020-12 semantics — so
    field-level documentation that helps the model call the tool is not lost.
    """
    if _depth > 30 or not isinstance(schema, (dict, list)):
        return schema
    if isinstance(schema, list):
        return [_inline_refs(x, _defs, _depth + 1) for x in schema]
    pool = {**(_defs or {}), **(schema.get("$defs") or {})}
    ref = schema.get("$ref", "")
    if isinstance(ref, str) and ref.startswith("#/$defs/") and ref[8:] in pool:
        inlined = _inline_refs(copy.deepcopy(pool[ref[8:]]), pool, _depth + 1)
        siblings = {
            k: _inline_refs(v, pool, _depth + 1)
            for k, v in schema.items()
            if k not in ("$ref", "$defs")
        }
        if isinstance(inlined, dict) and siblings:
            return {**inlined, **siblings}  # siblings win on overlap (2020-12)
        return inlined
    return {
        k: _inline_refs(v, pool, _depth + 1) for k, v in schema.items() if k != "$defs"
    }


_COUNTED_USAGE = ("prompt_tokens", "completion_tokens")


def _usage_change(chunk, reported):
    """Return the chunk with only its usage change, and the counts passed on.

    ``reported`` holds the counts one model call has passed on so far, or None
    before its first usage report. The first report passes unchanged. A later
    one carries its difference from ``reported``, or no usage when nothing
    changed; a count it omits keeps its last value.
    """
    usage = chunk["usage"]
    if reported is None:
        return chunk, {key: usage.get(key) or 0 for key in _COUNTED_USAGE}
    latest = {
        key: reported[key] if usage.get(key) is None else usage[key]
        for key in _COUNTED_USAGE
    }
    change = {key: latest[key] - reported[key] for key in _COUNTED_USAGE}
    chunk = {key: value for key, value in chunk.items() if key != "usage"}
    if any(change.values()):
        chunk["usage"] = {**change, "total_tokens": sum(change.values())}
    return chunk, latest


_VERTEX_LOCATION_RE = re.compile(r"^[A-Za-z0-9-]+$")
_VERTEX_PROJECT_RE = re.compile(r"^[A-Za-z0-9._:-]+$")


def _clean_optional(value: str | None) -> str | None:
    cleaned = (value or "").strip()
    return cleaned or None


def _is_azure_openai_host(host: str) -> bool:
    """Return True for Azure OpenAI / Cognitive Services resource hostnames."""
    if not host or host.startswith("."):
        return False
    return host.endswith(".openai.azure.com") or host.endswith(
        ".cognitiveservices.azure.com"
    )


def _has_openai_caller_tool(tools: Any) -> bool:
    """Return True when ``tools`` includes at least one function or custom tool.

    Mirrors ``agentcc-gateway/internal/providers/openai/responses_chat.go:HasOwnTool``.
    """
    if not tools:
        return False
    return any(
        not isinstance(tool, dict)
        or tool.get("type") in (None, "", "function", "custom")
        for tool in tools
    )


def operator_provider() -> str | None:
    """The provider the operator chose for Falcon chat and agent evaluators.

    None keeps the managed gateway. FALCON_AI_PROVIDER alone does not leave it:
    earlier versions ignored that name there, so an old value must not redirect
    every chat after an upgrade. FALCON_AI_USE_PROVIDER=true asks for it.
    """
    if os.environ.get("FALCON_AI_USE_PROVIDER", "").strip().lower() != "true":
        return None
    return _clean_optional(os.environ.get("FALCON_AI_PROVIDER"))


def _vertex_openai_base_url(project_id: str, location: str) -> str:
    """Return Google Vertex AI's OpenAI-compatible base URL for project/location."""
    clean_project = (project_id or "").strip()
    clean_location = (location or "us-central1").strip()
    if not clean_project or not _VERTEX_PROJECT_RE.fullmatch(clean_project):
        raise ValueError("Invalid Vertex AI project_id in saved credentials.")
    if not clean_location or not _VERTEX_LOCATION_RE.fullmatch(clean_location):
        raise ValueError("Invalid Vertex AI location in saved credentials.")
    host = (
        "aiplatform.googleapis.com"
        if clean_location == "global"
        else f"{clean_location}-aiplatform.googleapis.com"
    )
    return (
        f"https://{host}/v1beta1/projects/{clean_project}"
        f"/locations/{clean_location}/endpoints/openapi"
    )


class EmptyStreamError(RuntimeError):
    """Raised when an upstream streaming response closes without events."""


class FalconLLMClient:
    """LLM client supporting Anthropic (default) and OpenAI-compatible APIs."""

    def __init__(
        self,
        provider=None,
        model=None,
        max_tokens=None,
        temperature=None,
        reasoning_effort: str | None = None,
        *,
        api_key: str | None = None,
        api_url: str | None = None,
        bedrock_region: str | None = None,
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        aws_session_token: str | None = None,
        vertex_credentials: dict[str, Any] | None = None,
        vertex_location: str | None = None,
        require_explicit_credentials: bool = False,
    ):
        self.use_managed_gateway = provider is None
        self.provider = provider or os.environ.get("FALCON_AI_PROVIDER", "anthropic")
        # Default 16384 (TH-4501): the old 4096 cap truncated long tool-call
        # arguments — e.g. ``create_agent_definition(description=<long prompt>)``
        # lost content when the user's agent prompt exceeded ~16 KB, because the
        # model ran out of output budget mid-argument. 16K tokens gives ~64 KB of
        # output room while staying well within the per-call limits of every
        # provider we support (Claude Sonnet 4.x: 64K, GPT-4o: 16K, Gemini 2.5
        # Pro: 65K). Override via FALCON_AI_MAX_TOKENS if needed.
        self.max_tokens = max_tokens or int(
            os.environ.get("FALCON_AI_MAX_TOKENS", "16384")
        )
        self.temperature = (
            temperature
            if temperature is not None
            else float(os.environ.get("FALCON_AI_TEMPERATURE", "0.2"))
        )

        model_defaults = {
            "anthropic": "claude-sonnet-4-6",
            "bedrock": "us.anthropic.claude-sonnet-4-6",
            "openai": "gpt-4o-mini",
            "vertex_ai": "vertex_ai/gemini-3.7-flash",
        }
        if self.use_managed_gateway:
            self.model = model or "falcon_ai"
        else:
            self.model = model or os.environ.get(
                "FALCON_AI_MODEL",
                model_defaults.get(self.provider, "claude-sonnet-4-20250514"),
            )

        # Gateway cost from agentcc.metadata SSE event (accumulated across iterations)
        self._gateway_cost = 0.0
        self._simple_input_tokens = 0
        self._simple_output_tokens = 0
        # None preserves chat retries. Evaluations share one recovery budget
        # across transport retries and the final structured-answer attempt.
        self.retry_budget: int | None = None

        # Optional response format (e.g. {"type": "json_schema", ...}) — when set,
        # included in OpenAI-compatible and gateway requests to enforce
        # structured output. Used by eval paths to guarantee valid JSON.
        self.response_format: dict[str, Any] | None = None

        # Extended thinking — disabled by default, config-only for now
        self.enable_thinking = (
            os.environ.get("FALCON_AI_EXTENDED_THINKING", "").lower() == "true"
        )
        self.reasoning_effort: str | None = parse_reasoning_effort(reasoning_effort)

        self._require_explicit_credentials = bool(require_explicit_credentials)
        self.aws_access_key_id = _clean_optional(aws_access_key_id)
        self.aws_secret_access_key = _clean_optional(aws_secret_access_key)
        self.aws_session_token = _clean_optional(aws_session_token)
        self.vertex_credentials = (
            dict(vertex_credentials) if vertex_credentials is not None else None
        )
        self.bedrock_region: str = ""
        self.api_url: str | None = None
        self.api_key: str | None = None

        if self.use_managed_gateway:
            self.api_url = None
            self.api_key = None
        elif self._require_explicit_credentials:
            if self.provider == "bedrock":
                self.bedrock_region = (bedrock_region or "").strip()
                if not (
                    self.aws_access_key_id
                    and self.aws_secret_access_key
                    and self.bedrock_region
                ):
                    raise ValueError("Explicit AWS Bedrock credentials are required.")
            elif self.provider == "anthropic":
                self.api_url = (api_url or "https://api.anthropic.com").rstrip("/")
                self.api_key = (api_key or "").strip()
                if not self.api_key:
                    raise ValueError("Explicit Anthropic API key is required.")
            elif self.provider == "vertex_ai":
                if self.vertex_credentials is not None:
                    project_id = str(
                        self.vertex_credentials.get("project_id") or ""
                    ).strip()
                    location = (
                        vertex_location
                        or str(self.vertex_credentials.get("location") or "").strip()
                        or "us-central1"
                    )
                    self.api_url = (
                        api_url or _vertex_openai_base_url(project_id, location)
                    ).rstrip("/")
                    self.api_key = ""
                elif (api_key or "").strip() and (api_url or "").strip():
                    self.api_url = (api_url or "").strip().rstrip("/")
                    self.api_key = (api_key or "").strip()
                else:
                    raise ValueError("Explicit Vertex AI credentials are required.")
            else:
                self.api_url = (api_url or "https://api.openai.com").rstrip("/")
                self.api_key = (api_key or "").strip()
                if not self.api_key:
                    raise ValueError("Explicit OpenAI API key is required.")
        elif self.provider == "bedrock":
            # AWS Bedrock — uses boto3 with SigV4 auth, no API key needed
            self.bedrock_region = bedrock_region or os.environ.get(
                "AWS_BEDROCK_REGION", "us-west-2"
            )
            self.api_url = None
            self.api_key = None
        elif self.provider == "anthropic":
            self.api_url = (
                api_url
                if api_url is not None
                else os.environ.get("FALCON_AI_LLM_URL", "https://api.anthropic.com")
            )
            self.api_key = (
                api_key
                if api_key is not None
                else os.environ.get(
                    "FALCON_AI_API_KEY", os.environ.get("ANTHROPIC_API_KEY", "")
                )
            )
        elif self.provider == "vertex_ai" or self.provider.startswith("turing"):
            default_gw = os.environ.get(
                "AGENTCC_GATEWAY_URL", "http://agentcc-gateway:8080"
            )
            self.api_url = (
                api_url
                if api_url is not None
                else os.environ.get("AGENTCC_INTERNAL_URL", default_gw)
            )
            self.api_key = (
                api_key
                if api_key is not None
                else os.environ.get("AGENTCC_INTERNAL_API_KEY", "")
            )
        else:
            self.api_url = (
                api_url
                if api_url is not None
                else os.environ.get(
                    "FALCON_AI_LLM_URL",
                    os.environ.get("AGENTCC_GATEWAY_URL", "https://api.openai.com"),
                )
            )
            self.api_key = (
                api_key
                if api_key is not None
                else os.environ.get(
                    "FALCON_AI_API_KEY", os.environ.get("OPENAI_API_KEY", "")
                )
            )

    def _bedrock_client(self):
        import boto3

        if self._require_explicit_credentials and not (
            self.aws_access_key_id
            and self.aws_secret_access_key
            and self.bedrock_region
        ):
            raise ValueError("Explicit AWS Bedrock credentials are required.")
        client_kwargs: dict[str, Any] = {"region_name": self.bedrock_region}
        if self.aws_access_key_id and self.aws_secret_access_key:
            client_kwargs["aws_access_key_id"] = self.aws_access_key_id
            client_kwargs["aws_secret_access_key"] = self.aws_secret_access_key
            if self.aws_session_token:
                client_kwargs["aws_session_token"] = self.aws_session_token
        return boto3.client("bedrock-runtime", **client_kwargs)

    async def _resolve_bearer_token(self) -> str:
        if self.vertex_credentials is not None:
            creds_info = dict(self.vertex_credentials)
            creds_info.setdefault("token_uri", "https://oauth2.googleapis.com/token")

            def _mint() -> str:
                from google.auth.transport.requests import Request as GoogleAuthRequest
                from google.oauth2 import service_account

                creds = service_account.Credentials.from_service_account_info(
                    creds_info,
                    scopes=["https://www.googleapis.com/auth/cloud-platform"],
                )
                creds.refresh(GoogleAuthRequest())
                if not creds.token:
                    raise ValueError("Failed to obtain Vertex AI access token.")
                return str(creds.token)

            return await asyncio.to_thread(_mint)
        if self._require_explicit_credentials and not self.api_key:
            raise ValueError("Explicit provider API key is required.")
        return self.api_key or ""

    def _openai_chat_completions_url(self) -> str:
        base = (self.api_url or "").strip().rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if base.endswith(("/openapi", "/v1")):
            return f"{base}/chat/completions"
        # Google's address for a saved Gemini key ends in /openai and is
        # complete. An operator's own address with that path takes /v1.
        if self._require_explicit_credentials and base.endswith("/openai"):
            return f"{base}/chat/completions"
        return f"{base}/v1/chat/completions"

    def _is_agentcc_gateway_target(self) -> bool:
        """Return True when ``_stream_openai`` targets an agentcc-gateway endpoint."""
        url = (self.api_url or "").strip().rstrip("/")
        if not url:
            return False
        gateway_urls = {
            candidate.strip().rstrip("/")
            for candidate in (
                os.environ.get("AGENTCC_GATEWAY_URL", ""),
                os.environ.get("AGENTCC_INTERNAL_URL", ""),
            )
            if candidate.strip()
        }
        if any(
            url == candidate or url.startswith(f"{candidate}/")
            for candidate in gateway_urls
        ):
            return True
        host = (urlparse(url).hostname or "").lower()
        return host == "agentcc-gateway" or host.startswith("agentcc-gateway.")

    def _direct_openai_chat_vendor(self) -> str | None:
        """Return ``"openai"`` or ``"azure"`` only for direct OpenAI/Azure endpoints.

        Returns ``None`` for FutureAGI Gateway targets, OpenRouter, and custom
        OpenAI-compatible proxy URLs so OpenAI/Azure-specific Chat Completions
        tool-route refusals and effort rewrites are never applied to proxies.
        """
        if self._is_agentcc_gateway_target():
            return None
        provider_lower = (self.provider or "").strip().lower()
        url = (self.api_url or "").strip()
        if not url:
            return "openai" if provider_lower in ("", "openai") else None
        host = (urlparse(url).hostname or "").lower()
        if host == "api.openai.com":
            return "openai"
        if _is_azure_openai_host(host):
            return "azure"
        return None

    def _anthropic_messages_url(self) -> str:
        base = (self.api_url or "").strip().rstrip("/")
        if base.endswith("/messages"):
            return base
        if base.endswith("/v1"):
            return f"{base}/messages"
        return f"{base}/v1/messages"

    async def stream_completion(self, messages, tools=None):
        """Yield streaming chunks in OpenAI format (normalized from any provider)."""
        if self.use_managed_gateway:
            stream = self._stream_managed(messages, tools)
        elif self.provider == "bedrock":
            stream = self._stream_bedrock(messages, tools)
        elif self.provider == "anthropic":
            stream = self._stream_anthropic(messages, tools)
        else:
            stream = self._stream_openai(messages, tools)
        async with aclosing(stream):
            async for chunk in stream:
                yield chunk

    async def _stream_managed(self, messages, tools=None):
        from ee.licensing.managed_ai import stream_chat_completion

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        managed_effort = resolve_reasoning_effort_for_model(
            self.model,
            self.reasoning_effort,
            provider=None if self.use_managed_gateway else self.provider,
            for_gateway=True,
        )
        if managed_effort:
            payload["reasoning_effort"] = managed_effort
        if tools:
            # Flatten $defs/$ref — Vertex/Gemini (a managed gateway target)
            # rejects JSON-Schema refs, mirroring _stream_openai. Without this
            # the gateway returns 400 on tool-carrying managed calls.
            try:
                payload["tools"] = _inline_refs(tools)
            except Exception:
                logger.warning(
                    "tool_schema_flatten_failed_fallback_to_raw", exc_info=True
                )
                payload["tools"] = tools
        else:
            payload["tools"] = []
        if self.response_format:
            try:
                payload["response_format"] = _inline_refs(self.response_format)
            except Exception:
                logger.warning(
                    "response_format_flatten_failed_fallback_to_raw", exc_info=True
                )
                payload["response_format"] = self.response_format

        # The gateway relays the provider's usage, then repeats its latest
        # usage in the final frame (the one with agentcc_metadata). Callers
        # add every usage they see, so each report passes on only its change
        # from what this call has passed on: the yielded usage sums to the
        # latest report, and a call stopped midway keeps what it counted.
        # A reply is complete once the gateway sends [DONE], with or without a
        # finish reason; a stream that ends before it is reported as incomplete
        # by the transport (INCOMPLETE_STREAM).
        reported = None
        async with aclosing(stream_chat_completion(payload)) as stream:
            async for chunk in stream:
                metadata = chunk.get("agentcc_metadata")
                if metadata:
                    self._gateway_cost += metadata.get("cost", 0)
                if chunk.get("usage"):
                    chunk, reported = _usage_change(chunk, reported)

                for choice in chunk.get("choices") or []:
                    if choice.get("finish_reason") == "length":
                        choice["finish_reason"] = "max_tokens"
                yield chunk

    async def _stream_bedrock(self, messages, tools=None):
        """Stream from AWS Bedrock using boto3, yielding OpenAI-compatible chunks."""
        from ee.falcon_ai._compat import current_guard

        if current_guard() is not None:
            current_guard().abort("analysis_transport_not_allowed")

        system_content, api_messages = self._convert_messages_to_anthropic(messages)

        body = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": self.max_tokens,
            "messages": api_messages,
        }
        if system_content.strip():
            body["system"] = system_content.strip()
        bedrock_effort = bedrock_claude_effort_for_model(
            self.model, self.reasoning_effort
        )
        if bedrock_effort:
            body["output_config"] = {"effort": bedrock_effort}

        if tools:
            anthropic_tools = []
            for t in tools:
                func = t.get("function", {})
                anthropic_tools.append(
                    {
                        "name": func.get("name", ""),
                        "description": func.get("description", ""),
                        "input_schema": func.get(
                            "parameters", {"type": "object", "properties": {}}
                        ),
                    }
                )
            body["tools"] = anthropic_tools

        # Use an async queue so chunks are yielded incrementally
        q = asyncio.Queue()

        def _invoke():
            try:
                client = self._bedrock_client()
                client.meta.events.register(
                    "before-send.bedrock-runtime.InvokeModelWithResponseStream",
                    _bedrock_request_ready,
                )
                response = client.invoke_model_with_response_stream(
                    modelId=self.model,
                    contentType="application/json",
                    accept="application/json",
                    body=json.dumps(body),
                )
                for event in response["body"]:
                    chunk = json.loads(event["chunk"]["bytes"])
                    loop.call_soon_threadsafe(q.put_nowait, chunk)
            except Exception as e:
                loop.call_soon_threadsafe(q.put_nowait, {"error": str(e)})
            finally:
                loop.call_soon_threadsafe(q.put_nowait, None)

        loop = asyncio.get_event_loop()
        loop.run_in_executor(None, dispatch_worker(_invoke))

        # Convert Bedrock events to OpenAI-compatible format
        current_tool_use = None
        # Map Bedrock content_block index → contiguous OpenAI tool_calls index
        # so multiple parallel tool calls don't collapse to index=0.
        block_index_to_tool_index: dict[int, int] = {}
        next_tool_index = 0
        while True:
            event = await q.get()
            if event is None:
                break
            if "error" in event:
                raise RuntimeError(event["error"])
            event_type = event.get("type", "")

            if event_type == "content_block_start":
                block = event.get("content_block", {})
                if block.get("type") == "tool_use":
                    block_idx = event.get("index", 0)
                    tool_idx = next_tool_index
                    next_tool_index += 1
                    block_index_to_tool_index[block_idx] = tool_idx
                    current_tool_use = {
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "arguments": "",
                        "tool_index": tool_idx,
                    }
                    yield {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": tool_idx,
                                            "id": current_tool_use["id"],
                                            "function": {
                                                "name": current_tool_use["name"],
                                                "arguments": "",
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                        "model": self.model,
                    }

            elif event_type == "content_block_delta":
                delta = event.get("delta", {})
                if delta.get("type") == "text_delta":
                    yield {
                        "choices": [
                            {
                                "delta": {"content": delta.get("text", "")},
                                "finish_reason": None,
                            }
                        ],
                        "model": self.model,
                    }
                elif delta.get("type") == "input_json_delta" and current_tool_use:
                    current_tool_use["arguments"] += delta.get("partial_json", "")
                    block_idx = event.get("index", 0)
                    tool_idx = block_index_to_tool_index.get(
                        block_idx, current_tool_use["tool_index"]
                    )
                    yield {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": tool_idx,
                                            "function": {
                                                "arguments": delta.get(
                                                    "partial_json", ""
                                                )
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                        "model": self.model,
                    }

            elif event_type == "content_block_stop":
                if current_tool_use:
                    current_tool_use = None

            elif event_type == "message_delta":
                stop = event.get("delta", {}).get("stop_reason", "")
                usage = event.get("usage", {})
                finish = "tool_calls" if stop == "tool_use" else "stop"
                yield {
                    "choices": [{"delta": {}, "finish_reason": finish}],
                    "model": self.model,
                    "usage": {
                        "prompt_tokens": usage.get("input_tokens", 0),
                        "completion_tokens": usage.get("output_tokens", 0),
                    },
                }

    def _convert_messages_to_anthropic(self, messages):
        """Convert OpenAI-format messages to Anthropic format."""
        system_content = ""
        api_messages = []

        i = 0
        while i < len(messages):
            msg = messages[i]
            role = msg.get("role", "")

            if role == "system":
                system_content += msg["content"] + "\n"
                i += 1
                continue

            if role == "user":
                # Content can be a string or a list of content blocks (multimodal)
                api_messages.append({"role": "user", "content": msg["content"]})
                i += 1
                continue

            if role == "assistant":
                # Check if it has tool_calls (OpenAI format)
                tool_calls = msg.get("tool_calls", [])
                if tool_calls:
                    # Build Anthropic assistant message with tool_use blocks
                    content_blocks = []
                    if msg.get("content"):
                        content_blocks.append({"type": "text", "text": msg["content"]})
                    for tc in tool_calls:
                        func = tc.get("function", {})
                        try:
                            args = json.loads(func.get("arguments", "{}"))
                        except (ValueError, TypeError, RecursionError):
                            args = {}
                        content_blocks.append(
                            {
                                "type": "tool_use",
                                "id": tc.get("id", ""),
                                "name": func.get("name", ""),
                                "input": args,
                            }
                        )
                    api_messages.append(
                        {"role": "assistant", "content": content_blocks}
                    )

                    # Now collect all following tool results into a single user message
                    tool_results = []
                    j = i + 1
                    while j < len(messages) and messages[j].get("role") == "tool":
                        tool_msg = messages[j]
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_msg.get("tool_call_id", ""),
                                "content": tool_msg.get("content", ""),
                            }
                        )
                        j += 1
                    if tool_results:
                        api_messages.append({"role": "user", "content": tool_results})
                    i = j
                    continue
                else:
                    api_messages.append(
                        {"role": "assistant", "content": msg.get("content", "")}
                    )
                    i += 1
                    continue

            if role == "tool":
                # Orphaned tool result (shouldn't happen but handle gracefully)
                api_messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": msg.get("tool_call_id", ""),
                                "content": msg.get("content", ""),
                            }
                        ],
                    }
                )
                i += 1
                continue

            # Unknown role — skip
            i += 1

        return system_content.strip(), api_messages

    async def _stream_anthropic(self, messages, tools=None):
        """Stream from Anthropic Messages API, yielding OpenAI-compatible chunks."""
        system_content, api_messages = self._convert_messages_to_anthropic(messages)

        payload = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "stream": True,
            "messages": api_messages,
        }
        if system_content.strip():
            payload["system"] = system_content.strip()
        claude_effort = claude_effort_for_model(self.model, self.reasoning_effort)
        if claude_effort:
            payload["output_config"] = {"effort": claude_effort}

        # TODO: When FALCON_AI_EXTENDED_THINKING=true, add thinking parameter:
        # payload["thinking"] = {"type": "enabled", "budget_tokens": 4096}
        # Requires anthropic-version 2025-04-01+ and temperature=1

        if tools:
            # Convert OpenAI tool format to Anthropic format
            anthropic_tools = []
            for t in tools:
                func = t.get("function", {})
                anthropic_tools.append(
                    {
                        "name": func.get("name", ""),
                        "description": func.get("description", ""),
                        "input_schema": func.get(
                            "parameters", {"type": "object", "properties": {}}
                        ),
                    }
                )
            payload["tools"] = anthropic_tools

        if self._require_explicit_credentials and not self.api_key:
            raise ValueError("Explicit Anthropic API key is required.")
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        }

        async with httpx.AsyncClient(
            timeout=300.0, **_model_client_options()
        ) as client:
            async with client.stream(
                "POST",
                self._anthropic_messages_url(),
                json=payload,
                headers=headers,
            ) as response:
                if response.status_code >= 400:
                    error_body = await response.aread()
                    logger.error(
                        "anthropic_api_error",
                        status=response.status_code,
                        body=error_body.decode()[:500],
                    )
                response.raise_for_status()

                # Track tool use blocks being built
                current_tool_use = None
                # Map Anthropic content_block index → contiguous OpenAI
                # tool_calls index so parallel tool calls stay separate.
                block_index_to_tool_index: dict[int, int] = {}
                next_tool_index = 0

                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data_str = line[6:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue

                    try:
                        event = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue

                    event_type = event.get("type", "")

                    # Convert Anthropic SSE events to OpenAI-compatible chunks
                    if event_type == "content_block_start":
                        block = event.get("content_block", {})
                        if block.get("type") == "tool_use":
                            tool_idx = next_tool_index
                            next_tool_index += 1
                            block_index_to_tool_index[event.get("index", 0)] = tool_idx
                            current_tool_use = {
                                "id": block.get("id", ""),
                                "name": block.get("name", ""),
                                "arguments": "",
                                "tool_index": tool_idx,
                            }
                            # Emit tool call start in OpenAI format
                            yield {
                                "choices": [
                                    {
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    "index": tool_idx,
                                                    "id": current_tool_use["id"],
                                                    "function": {
                                                        "name": current_tool_use[
                                                            "name"
                                                        ],
                                                        "arguments": "",
                                                    },
                                                }
                                            ]
                                        },
                                        "finish_reason": None,
                                    }
                                ],
                                "model": self.model,
                            }

                    elif event_type == "content_block_delta":
                        delta = event.get("delta", {})
                        if delta.get("type") == "text_delta":
                            yield {
                                "choices": [
                                    {
                                        "delta": {"content": delta.get("text", "")},
                                        "finish_reason": None,
                                    }
                                ],
                                "model": self.model,
                            }
                        elif delta.get("type") == "input_json_delta":
                            # Tool arguments streaming
                            if current_tool_use:
                                partial = delta.get("partial_json", "")
                                current_tool_use["arguments"] += partial
                                tool_idx = block_index_to_tool_index.get(
                                    event.get("index", 0),
                                    current_tool_use["tool_index"],
                                )
                                yield {
                                    "choices": [
                                        {
                                            "delta": {
                                                "tool_calls": [
                                                    {
                                                        "index": tool_idx,
                                                        "function": {
                                                            "arguments": partial
                                                        },
                                                    }
                                                ]
                                            },
                                            "finish_reason": None,
                                        }
                                    ],
                                    "model": self.model,
                                }

                    elif event_type == "content_block_stop":
                        if current_tool_use:
                            current_tool_use = None

                    elif event_type == "message_delta":
                        stop_reason = event.get("delta", {}).get("stop_reason", "")
                        usage = event.get("usage", {})
                        # Map Anthropic stop reasons to OpenAI finish reasons
                        if stop_reason == "tool_use":
                            finish = "tool_calls"
                        elif stop_reason == "max_tokens":
                            finish = "max_tokens"
                        else:
                            finish = "stop"
                        yield {
                            "choices": [{"delta": {}, "finish_reason": finish}],
                            "model": self.model,
                            "usage": {
                                "prompt_tokens": usage.get("input_tokens", 0),
                                "completion_tokens": usage.get("output_tokens", 0),
                            },
                        }

                    elif event_type == "message_start":
                        msg = event.get("message", {})
                        usage = msg.get("usage", {})
                        if usage:
                            yield {
                                "choices": [{"delta": {}, "finish_reason": None}],
                                "model": msg.get("model", self.model),
                                "usage": {
                                    "prompt_tokens": usage.get("input_tokens", 0),
                                    "completion_tokens": usage.get("output_tokens", 0),
                                },
                            }

    async def _stream_openai(self, messages, tools=None):
        """Stream from OpenAI-compatible API."""
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        is_gateway_target = self._is_agentcc_gateway_target()
        effective_effort = resolve_reasoning_effort_for_model(
            self.model,
            self.reasoning_effort,
            provider=self.provider,
            for_gateway=is_gateway_target,
        )
        direct_vendor = self._direct_openai_chat_vendor()
        if direct_vendor is not None and _has_openai_caller_tool(tools):
            is_azure = direct_vendor == "azure"
            tool_route = openai_chat_tool_route(self.model, azure=is_azure)
            if tool_route in ("tools_on_responses", "not_on_chat"):
                vendor_label = "Azure OpenAI" if is_azure else "OpenAI"
                raise ProviderRequestRefusalError(
                    f"Model {self.model!r} requires {vendor_label}'s Responses API "
                    "for tool calling and cannot be used with function tools over "
                    f"direct {vendor_label} Chat Completions. Route this model through "
                    "the FutureAGI Gateway (which translates tool calls to "
                    "/v1/responses automatically) or choose a Chat Completions "
                    "tool-compatible model.",
                    status_code=400,
                )
            if tool_route == "tools_only_with_none":
                # OpenAI rejects tool calls on gpt-5.6*, gpt-6-sol*, and
                # gpt-6-luna* (and Azure on gpt-6-sol*, gpt-6-luna*, and
                # gpt-6.1-terra*) unless reasoning_effort is explicitly "none".
                effective_effort = "none"
            elif tool_route == "tools_without_effort" and effective_effort != "none":
                # Chat Completions refuses tools beside a non-"none"
                # reasoning_effort on OpenAI gpt-5.4*/gpt-5.5* and Azure
                # gpt-5.6*; omit it here.
                effective_effort = None
        if effective_effort:
            payload["reasoning_effort"] = effective_effort
        if is_openai_reasoning_model(self.model):
            if "max_tokens" in payload:
                payload["max_completion_tokens"] = payload.pop("max_tokens")
            if effective_effort != "none" and payload.get("temperature") != 1.0:
                payload.pop("temperature", None)
        elif is_openai_gpt5_chat_model(self.model):
            if "max_tokens" in payload:
                payload["max_completion_tokens"] = payload.pop("max_tokens")
        if tools:
            try:
                payload["tools"] = _inline_refs(tools)
            except Exception:
                logger.warning(
                    "tool_schema_flatten_failed_fallback_to_raw", exc_info=True
                )
                payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if self.response_format:
            try:
                payload["response_format"] = _inline_refs(self.response_format)
            except Exception:
                logger.warning(
                    "response_format_flatten_failed_fallback_to_raw", exc_info=True
                )
                payload["response_format"] = self.response_format

        token = await self._resolve_bearer_token()
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        }
        if not self._require_explicit_credentials:
            headers["x-agentcc-include-metadata"] = "true"

        async with httpx.AsyncClient(
            timeout=300.0, **_model_client_options()
        ) as client:
            async with client.stream(
                "POST",
                self._openai_chat_completions_url(),
                json=payload,
                headers=headers,
            ) as response:
                if response.status_code >= 400:
                    # Read the error body so a refusal can name the
                    # provider's reason once the stream is closed. A failed
                    # read must not turn the 4xx into a retried failure.
                    try:
                        await response.aread()
                    except httpx.HTTPError:
                        pass
                    if response.status_code == 404:
                        logger.warning(
                            "llm_client_endpoint_or_model_not_found",
                            provider=self.provider,
                            model=self.model,
                            status_code=404,
                            category="not_found",
                        )
                response.raise_for_status()
                last_usage = None
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:]
                    if data == "[DONE]":
                        break
                    chunk = json.loads(data)
                    # Capture gateway billing metadata from the final chunk.
                    _agentcc_meta = chunk.get("agentcc_metadata")
                    if _agentcc_meta:
                        self._gateway_cost += _agentcc_meta.get("cost", 0)
                        usage = chunk.get("usage") or _agentcc_meta.get("usage")
                        if not usage:
                            prompt_tokens = _agentcc_meta.get(
                                "prompt_tokens", _agentcc_meta.get("input_tokens", 0)
                            )
                            completion_tokens = _agentcc_meta.get(
                                "completion_tokens",
                                _agentcc_meta.get("output_tokens", 0),
                            )
                            if prompt_tokens or completion_tokens:
                                usage = {
                                    "prompt_tokens": prompt_tokens,
                                    "completion_tokens": completion_tokens,
                                    "total_tokens": _agentcc_meta.get(
                                        "total_tokens",
                                        prompt_tokens + completion_tokens,
                                    ),
                                }
                        if usage:
                            usage = {
                                "prompt_tokens": usage.get(
                                    "prompt_tokens", usage.get("input_tokens", 0)
                                ),
                                "completion_tokens": usage.get(
                                    "completion_tokens", usage.get("output_tokens", 0)
                                ),
                                "total_tokens": usage.get("total_tokens")
                                or (
                                    usage.get(
                                        "prompt_tokens", usage.get("input_tokens", 0)
                                    )
                                    + usage.get(
                                        "completion_tokens",
                                        usage.get("output_tokens", 0),
                                    )
                                ),
                            }
                            chunk["usage"] = usage
                        if chunk.get("usage") and chunk["usage"] == last_usage:
                            chunk = {k: v for k, v in chunk.items() if k != "usage"}
                    elif chunk.get("usage"):
                        last_usage = chunk["usage"]
                    yield chunk

    def take_retry(self) -> bool:
        """Consume an optional run-wide recovery budget (not a tool iteration)."""
        if self.retry_budget is None:
            return True
        if self.retry_budget <= 0:
            return False
        self.retry_budget -= 1
        return True

    async def stream_with_retry(self, messages, tools=None, max_retries=3):
        """Stream completion with retry on retryable errors.

        Uses exponential backoff with 25% jitter to prevent thundering herd.
        Retries on status codes in RETRYABLE_STATUS_CODES and on connection/timeout errors.
        """
        from ee.falcon_ai._compat import before_async_send

        for attempt in range(max_retries):
            # The outer AgentLoop checkpoint does not cover retries/backoff.
            await before_async_send()
            try:
                yielded_any_chunk = False
                async with aclosing(self.stream_completion(messages, tools)) as stream:
                    async for chunk in stream:
                        yielded_any_chunk = True
                        yield chunk
                if not yielded_any_chunk:
                    raise EmptyStreamError(
                        "LLM upstream returned an empty stream with no chunks"
                    )
                return
            except EmptyStreamError as e:
                if attempt >= max_retries - 1 or not self.take_retry():
                    raise

                base_delay = min(2**attempt, 30)
                jitter = base_delay * 0.25 * random.random()
                delay = base_delay + jitter
                logger.warning(
                    "llm_retry_empty_stream",
                    error=str(e),
                    attempt=attempt + 1,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue
            except ManagedServiceError as e:
                # Evaluation-only recovery: preserve chat's error propagation,
                # never restart partial streams or retry entitlement errors.
                if (
                    self.retry_budget is None
                    or e.code not in RETRYABLE_MANAGED_CODES
                    or attempt >= max_retries - 1
                    or yielded_any_chunk
                    or _outlasts_retry(e.retry_after)
                    or not self.take_retry()
                ):
                    raise

                base_delay = min(2**attempt, 30)
                delay = base_delay + base_delay * 0.25 * random.random()
                if e.retry_after is not None:
                    delay = e.retry_after
                logger.warning(
                    "llm_retry_managed",
                    error_code=e.code,
                    attempt=attempt + 1,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue
            except httpx.HTTPStatusError as e:
                status = e.response.status_code
                evaluation = self.retry_budget is not None
                header = e.response.headers.get("Retry-After")
                if status != 429:
                    retry_after = None
                elif evaluation:
                    retry_after = parse_retry_after(header)
                else:
                    # Chat honours only a number of seconds; an HTTP date
                    # falls back to its normal backoff, as before.
                    retry_after = _seconds_retry_after(header)
                if (
                    status not in RETRYABLE_STATUS_CODES
                    or attempt >= max_retries - 1
                    or (
                        evaluation
                        and (yielded_any_chunk or _outlasts_retry(retry_after))
                    )
                    or not self.take_retry()
                ):
                    raise

                # Exponential backoff with 25% jitter
                base_delay = min(2**attempt, 30)
                jitter = base_delay * 0.25 * random.random()
                delay = base_delay + jitter

                if status == 429:
                    # Honor Retry-After header if present
                    if retry_after is not None:
                        delay = (
                            retry_after
                            if evaluation
                            else min(retry_after, CHAT_MAX_RETRY_AFTER_SECONDS)
                        )
                    logger.warning(
                        "llm_retry_rate_limit",
                        status=429,
                        attempt=attempt + 1,
                        delay=round(delay, 2),
                    )
                else:
                    logger.warning(
                        "llm_retry",
                        status=status,
                        attempt=attempt + 1,
                        delay=round(delay, 2),
                    )
                await asyncio.sleep(delay)
                continue
            except (
                httpx.TimeoutException,
                httpx.ConnectError,
                httpx.RemoteProtocolError,
                httpx.ReadError,
            ) as e:
                if (
                    # Read/protocol recovery is evaluation-only; chat keeps its
                    # existing propagation policy for these failures.
                    (
                        self.retry_budget is None
                        and isinstance(e, (httpx.RemoteProtocolError, httpx.ReadError))
                    )
                    or attempt >= max_retries - 1
                    or (self.retry_budget is not None and yielded_any_chunk)
                    or not self.take_retry()
                ):
                    raise
                # Exponential backoff with 25% jitter
                base_delay = min(2**attempt, 30)
                jitter = base_delay * 0.25 * random.random()
                delay = base_delay + jitter
                logger.warning(
                    "llm_retry_connection",
                    error=str(e),
                    attempt=attempt + 1,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue

    async def _call_llm_simple_with_stop_reason(
        self,
        system_prompt,
        user_content,
        max_tokens=256,
        temperature=0.3,
        model=None,
        timeout=30.0,
    ):
        """Non-streaming LLM call returning ``(text, stop_reason)``.

        Uses the managed gateway or the explicitly configured provider.
        """
        if self.use_managed_gateway:
            from ee.licensing.managed_ai import chat_completion, response_content

            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": user_content})
            response = await asyncio.to_thread(
                chat_completion,
                {
                    "model": self.model,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                },
                # Without this the managed transports apply their own read
                # timeouts (30 s self-hosted, 300 s cloud) instead of the
                # caller's.
                timeout=timeout,
            )
            stop_reason = None
            if isinstance(response, dict):
                usage = response.get("usage")
                if isinstance(usage, dict):
                    self._simple_input_tokens += int(usage.get("prompt_tokens") or 0)
                    self._simple_output_tokens += int(
                        usage.get("completion_tokens") or 0
                    )
                cost = response.get("_agentcc_cost")
                if isinstance(cost, (int, float)) and cost > 0:
                    self._gateway_cost += float(cost)
                choices = response.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    stop_reason = choices[0].get("finish_reason")
            return response_content(response), stop_reason

        model = model or self.model

        if self.provider == "bedrock":
            from ee.falcon_ai._compat import current_guard

            if current_guard() is not None:
                current_guard().abort("analysis_transport_not_allowed")
            from channels.db import database_sync_to_async

            body = {
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": user_content}],
            }
            if system_prompt:
                body["system"] = system_prompt

            def _invoke():
                client = self._bedrock_client()
                client.meta.events.register(
                    "before-send.bedrock-runtime.InvokeModel", _bedrock_request_ready
                )
                resp = client.invoke_model(
                    modelId=model,
                    contentType="application/json",
                    accept="application/json",
                    body=json.dumps(body),
                )
                data = json.loads(resp["body"].read())
                stop_reason = data.get("stop_reason")
                content = data.get("content", [])
                if content and content[0].get("type") == "text":
                    return content[0]["text"].strip(), stop_reason
                return "", stop_reason

            return await database_sync_to_async(_invoke)()

        if self.provider == "anthropic":
            if self._require_explicit_credentials and not self.api_key:
                raise ValueError("Explicit Anthropic API key is required.")
            payload = {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": [{"role": "user", "content": user_content}],
            }
            if system_prompt:
                payload["system"] = system_prompt
            headers = {
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            }
            async with httpx.AsyncClient(
                timeout=timeout, **_model_client_options()
            ) as client:
                resp = await client.post(
                    self._anthropic_messages_url(), json=payload, headers=headers
                )
                resp.raise_for_status()
                data = resp.json()
                stop_reason = data.get("stop_reason")
                content = data.get("content", [])
                if content and content[0].get("type") == "text":
                    return content[0]["text"].strip(), stop_reason
                return "", stop_reason
        else:
            token = await self._resolve_bearer_token()
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": user_content})
            payload = {
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            }
            async with httpx.AsyncClient(
                timeout=timeout, **_model_client_options()
            ) as client:
                resp = await client.post(
                    self._openai_chat_completions_url(), json=payload, headers=headers
                )
                resp.raise_for_status()
                data = resp.json()
                choices = data.get("choices") or []
                stop_reason = (
                    choices[0].get("finish_reason")
                    if choices and isinstance(choices[0], dict)
                    else None
                )
                text = (
                    (choices[0].get("message") or {}).get("content") or ""
                    if choices and isinstance(choices[0], dict)
                    else ""
                ).strip()
                return text, stop_reason

    async def _call_llm_simple(
        self,
        system_prompt,
        user_content,
        max_tokens=256,
        temperature=0.3,
        model=None,
        timeout=30.0,
    ):
        """Non-streaming LLM call. Returns the text response or empty string.

        Uses the managed gateway or the explicitly configured provider.
        """
        text, _ = await self._call_llm_simple_with_stop_reason(
            system_prompt,
            user_content,
            max_tokens=max_tokens,
            temperature=temperature,
            model=model,
            timeout=timeout,
        )
        return text

    async def generate_title(self, user_message, assistant_response):
        """Generate a short conversation title (non-streaming)."""
        user_content = (
            f"Generate a concise 3-5 word title for this conversation. "
            f"Reply with ONLY the title, nothing else.\n\n"
            f"User: {user_message[:200]}\nAssistant: {assistant_response[:200]}"
        )
        result = await self._call_llm_simple(
            system_prompt="",
            user_content=user_content,
            max_tokens=30,
            temperature=0.3,
            timeout=15.0,
        )
        return result.strip('"') if result else "New conversation"

    async def generate_summary(self, system_prompt, conversation_text):
        """Generate a context compaction summary using the LLM.

        Uses a smaller, cheaper model (haiku) for fast summarization.
        Keeps input under 30K chars to stay well within API limits.
        """
        # Truncate aggressively — we only need the key facts
        truncated = conversation_text[:30000]
        if len(conversation_text) > 30000:
            truncated += "\n\n[... older messages omitted ...]"

        user_content = f"Summarize this conversation:\n\n{truncated}"
        direct_models = ("bedrock", "vertex_ai")
        if self._require_explicit_credentials and self.provider in direct_models:
            model = self.model
        else:
            model = (
                "claude-haiku-4-5-20251001"
                if self.provider == "anthropic"
                else "gpt-4o-mini"
            )
        truncation_reasons = {"max_tokens", "length"}
        result, stop_reason = await self._call_llm_simple_with_stop_reason(
            system_prompt=system_prompt,
            user_content=user_content,
            max_tokens=2048,
            temperature=0.2,
            model=model,
            timeout=60.0,
        )
        if stop_reason in truncation_reasons:
            logger.warning(
                "summary_truncated_retrying",
                stop_reason=stop_reason,
                initial_max_tokens=2048,
                retry_max_tokens=4096,
            )
            result, stop_reason = await self._call_llm_simple_with_stop_reason(
                system_prompt=system_prompt,
                user_content=user_content,
                max_tokens=4096,
                temperature=0.2,
                model=model,
                timeout=60.0,
            )
            if stop_reason in truncation_reasons:
                logger.warning(
                    "summary_truncated_aborted",
                    stop_reason=stop_reason,
                    max_tokens=4096,
                )
                return ""
        return result or ""
