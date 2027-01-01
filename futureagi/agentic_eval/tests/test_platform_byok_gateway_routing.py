"""Unit and real-gateway subprocess regression tests for org-bound BYOK routing.

Routing is off unless the operator sets AGENTCC_PLATFORM_BYOK_ROUTING_ENABLED.
Every test here runs with it on, except the ones that take ``default_routing``.

Covers:
- The default: every own-key call reaches the provider directly, exactly once.
- All 4 LLMHandler paths (sync, async, sync streaming / Playground, async streaming)
  for both Settings > AI Providers keys and Gateway BYOK rows.
- Eval judges (LLM._try_gateway_completion sync & async) while keeping the non-BYOK
  fallback path untouched and never mapping 403 org_mismatch to a guardrail refusal.
- Experiment prompt routing (provider_policy.guarded_completion & prompt_response).
- Real compiled `go build` agentcc-gateway subprocess test covering:
  * 25-row Run prompt column on Gateway BYOK key (25 org log rows + metadata, 0 org_mismatch)
  * 25-row Run prompt column on Settings > AI Providers key (0 key leak in logs/headers)
  * Eval judge, Experiment prompt, and Prompt Playground streaming calls
  * Org deny-regex guardrail refusal (403 guardrail_error propagated, never falls back)
  * Org hard budget refusal (429 org_budget_exceeded propagated, never falls back)
  * Org isolation (403 org_mismatch) & non-platform/public header rejection
  * Zero double charge (0 GATEWAY_REQUEST billing events for platform key log rows)
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import subprocess
import threading
import time
from datetime import UTC
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from django.test import override_settings

from accounts.models import Organization
from agentcc.models import AgentccRequestLog
from agentcc.services import gateway_client as gw_client_mod
from agentcc.services import log_ingestion
from agentcc.services.platform_key import (
    PROVIDER_HINT_HEADER,
    PROVIDER_KEY_HEADER,
    get_or_provision_org_platform_key,
)
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler import (
    LLMHandler,
)
from model_hub.utils.model_endpoints import capture_llm_messages
from tfc.temporal.experiments import provider_policy

ROUTING_SWITCH = "AGENTCC_PLATFORM_BYOK_ROUTING_ENABLED"


@pytest.fixture(autouse=True)
def _routing_on(monkeypatch):
    monkeypatch.setenv(ROUTING_SWITCH, "true")


@pytest.fixture
def default_routing(monkeypatch):
    """A gateway is configured and could mint a platform key, and the operator
    has not set the switch. Yields the mock that would mint the key."""
    monkeypatch.delenv(ROUTING_SWITCH)
    monkeypatch.setenv("AGENTCC_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8080")
    with patch(
        "agentcc.services.platform_key.get_or_provision_org_platform_key",
        return_value=(MagicMock(), "sk-agentcc-platform-unit"),
    ) as provision:
        yield provision


# ---------------------------------------------------------------------------
# Unit tests: all 4 LLMHandler paths, eval judges, non-BYOK fallback, policies
# ---------------------------------------------------------------------------


class _FakeUsage(dict):
    def __init__(self, prompt_tokens=10, completion_tokens=4, total_tokens=14):
        super().__init__(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        )
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.total_tokens = total_tokens

    def model_dump(self):
        return dict(self)


def _fake_completion(content="ok", model="gpt-4o-mini"):
    usage = _FakeUsage(10, 4, 14)
    return SimpleNamespace(
        model=model,
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=None),
                finish_reason="stop",
            )
        ],
        usage=usage,
        model_dump=lambda: {
            "model": model,
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": dict(usage),
        },
    )


def _fake_stream_chunks(text="hello stream", model="gpt-4o-mini"):
    usage = _FakeUsage(8, 3, 11)
    return [
        SimpleNamespace(
            model=model,
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=text, tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            model=model,
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=usage,
            model_dump=lambda: {"model": model, "usage": dict(usage)},
        ),
    ]


class _AsyncChunkIter:
    def __init__(self, chunks):
        self._iter = iter(chunks)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


def _make_ctx(**overrides):
    defaults = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "organization_id": "00000000-0000-0000-0000-000000000001",
        "workspace_id": "ws-1",
        "provider": "openai",
        "api_key": "sk-settings-unit-1234",
        "uses_saved_provider_key": True,
        "uses_gateway_provider_key": False,
        "dataset_id": "ds-1",
        "run_id": "run-1",
        "template_id": "tpl-1",
        "run_type": "dataset_column",
        "source": "run_prompt",
    }
    defaults.update(overrides)
    return ModelHandlerContext(**defaults)


@pytest.mark.parametrize("uses_saved,uses_gw", [(True, False), (False, True)])
def test_by_default_run_prompt_calls_the_provider_directly_once(
    default_routing, uses_saved, uses_gw
):
    """Sync, async, streamed or not: one provider call per run, so no gateway
    limit refuses it, and no gateway time limit cuts it off and repeats it."""
    sync_ws = MagicMock()
    sync_ws.is_streaming_stopped.return_value = False
    async_ws = MagicMock()
    for name in ("started", "running", "completed", "stopped", "error"):
        setattr(async_ws, f"send_{name}_message", AsyncMock())
    async_ws.is_streaming_stopped = AsyncMock(return_value=False)
    keys = {
        "uses_saved_provider_key": uses_saved,
        "uses_gateway_provider_key": uses_gw,
    }
    handler = LLMHandler(_make_ctx(ws_manager=sync_ws, **keys))
    async_handler = LLMHandler(_make_ctx(ws_manager=async_ws, **keys))

    with patch(
        "litellm.completion", return_value=_fake_completion("sync-direct")
    ) as direct:
        response = handler.execute_sync(streaming=False)
    assert response.response == "sync-direct"
    direct.assert_called_once()
    assert direct.call_args.kwargs["api_key"] == "sk-settings-unit-1234"

    with patch(
        "litellm.completion", return_value=iter(_fake_stream_chunks("stream-direct"))
    ) as direct:
        response = handler.execute_sync(streaming=True)
    assert response.response == "stream-direct"
    direct.assert_called_once()

    with patch(
        "litellm.acompletion", AsyncMock(return_value=_fake_completion("async-direct"))
    ) as direct:
        response = asyncio.run(async_handler.execute_async(streaming=False))
    assert response.response == "async-direct"
    direct.assert_awaited_once()

    chunks = _AsyncChunkIter(_fake_stream_chunks("astream-direct"))
    with patch("litellm.acompletion", AsyncMock(return_value=chunks)) as direct:
        response = asyncio.run(async_handler.execute_async(streaming=True))
    assert response.response == "astream-direct"
    direct.assert_awaited_once()

    default_routing.assert_not_called()


def test_by_default_a_judge_calls_the_provider_directly_once(default_routing):
    judge = LLM.__new__(LLM)
    judge.provider = "openai"
    judge.model_name = "gpt-4o-mini"
    judge.temperature = 0.0
    judge.max_tokens = 128
    judge.history = []
    judge.optimizer = False
    judge.api_key = "sk-judge-settings-key"
    judge.org_id = "00000000-0000-0000-0000-000000000001"
    judge.workspace_id = None
    judge.is_judge = True
    judge.config = {}
    judge.cost = {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}
    judge.token_usage = {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0}
    judge.provider_api_keys = {}
    judge.last_finish_reason = None
    judge._gateway_client = None
    judge._async_gateway_client = None
    messages = [{"role": "user", "content": "hi"}]

    with (
        patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        patch(
            "model_hub.services.gateway_provider_keys.lookup_gateway_provider_credential"
        ) as lookup,
        patch(
            "litellm.completion", return_value=_fake_completion("judge-direct")
        ) as direct,
    ):
        assert judge._get_completion_content(messages=messages) == "judge-direct"
        direct.assert_called_once()
        assert direct.call_args.kwargs["api_key"] == "sk-judge-settings-key"

        payload = {"model": "gpt-4o-mini", "messages": messages}
        assert asyncio.run(judge._try_gateway_completion_async(payload)) is None

    lookup.assert_not_called()
    default_routing.assert_not_called()


def test_by_default_an_experiment_prompt_calls_the_provider_directly_once(
    default_routing,
):
    payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "organization_id": "00000000-0000-0000-0000-000000000001",
        "api_key": "sk-exp-key",
        "provider": "openai",
    }
    with patch(
        "model_hub.utils.model_endpoints.guarded_completion",
        return_value=_fake_completion("experiment-direct"),
    ) as direct:
        response = provider_policy.guarded_completion(payload)

    assert response.choices[0].message.content == "experiment-direct"
    direct.assert_called_once_with(**payload, drop_params=True)
    default_routing.assert_not_called()


@pytest.mark.parametrize(
    "uses_saved,uses_gw,expect_hdr_key",
    [
        (True, False, True),
        (False, True, False),
    ],
)
def test_llm_handler_all_four_paths_route_via_org_gateway(
    uses_saved, uses_gw, expect_hdr_key
):
    sync_ws = MagicMock()
    sync_ws.is_streaming_stopped.return_value = False
    async_ws = MagicMock()
    async_ws.send_started_message = AsyncMock()
    async_ws.send_running_message = AsyncMock()
    async_ws.send_completed_message = AsyncMock()
    async_ws.send_stopped_message = AsyncMock()
    async_ws.send_error_message = AsyncMock()
    async_ws.is_streaming_stopped = AsyncMock(return_value=False)

    ctx = _make_ctx(
        uses_saved_provider_key=uses_saved,
        uses_gateway_provider_key=uses_gw,
        ws_manager=sync_ws,
    )
    async_ctx = _make_ctx(
        uses_saved_provider_key=uses_saved,
        uses_gateway_provider_key=uses_gw,
        ws_manager=async_ws,
    )
    handler = LLMHandler(ctx)
    async_handler = LLMHandler(async_ctx)

    sync_client = MagicMock()
    sync_client.chat.completions.create.side_effect = [
        _fake_completion("sync-ok"),
        iter(_fake_stream_chunks("stream-ok")),
    ]
    async_client = MagicMock()
    async_client.chat.completions.create = AsyncMock(
        side_effect=[
            _fake_completion("async-ok"),
            _AsyncChunkIter(_fake_stream_chunks("astream-ok")),
        ]
    )

    def _fake_get_client(org_id, *, async_client=False, timeout=120.0):
        return (async_client_obj if async_client else sync_client), MagicMock()

    async_client_obj = async_client

    with (
        patch(
            "agentcc.services.platform_key.get_org_gateway_client",
            side_effect=_fake_get_client,
        ),
        patch(
            "litellm.completion", side_effect=AssertionError("must not call litellm")
        ),
        patch(
            "litellm.acompletion", side_effect=AssertionError("must not call litellm")
        ),
    ):
        r_sync = handler.execute_sync(streaming=False)
        r_stream = handler.execute_sync(streaming=True)
        r_async = asyncio.run(async_handler.execute_async(streaming=False))
        r_astream = asyncio.run(async_handler.execute_async(streaming=True))

    assert r_sync.response == "sync-ok"
    assert r_stream.response == "stream-ok"
    assert r_async.response == "async-ok"
    assert r_astream.response == "astream-ok"

    for call in (
        sync_client.chat.completions.create.call_args_list
        + async_client.chat.completions.create.call_args_list
    ):
        hdrs = call.kwargs["extra_headers"]
        assert hdrs["X-Org-Id"] == ctx.organization_id
        assert hdrs["X-Fi-Source"] == "run_prompt"
        assert hdrs["X-Fi-Dataset-Id"] == "ds-1"
        assert hdrs["X-Fi-Run-Id"] == "run-1"
        assert hdrs["X-Fi-Template-Id"] == "tpl-1"
        assert hdrs["X-Fi-Workspace-Id"] == "ws-1"
        if expect_hdr_key:
            assert hdrs[PROVIDER_KEY_HEADER] == "sk-settings-unit-1234"
            assert hdrs[PROVIDER_HINT_HEADER] == "openai"
        else:
            assert PROVIDER_KEY_HEADER not in hdrs


@pytest.mark.parametrize("own_key", [True, False])
def test_an_experiment_row_keeps_the_messages_it_sent(own_key):
    """An evaluation that reads the prompt ("Answers the request") is scored
    from them, whichever way the call took."""
    ctx = _make_ctx(uses_saved_provider_key=own_key)
    client = MagicMock()
    client.chat.completions.create.return_value = _fake_completion()

    with (
        patch(
            "agentcc.services.platform_key.get_org_gateway_client",
            return_value=(client, MagicMock()),
        ),
        patch("litellm.completion", return_value=_fake_completion()) as direct,
        capture_llm_messages() as sent,
    ):
        LLMHandler(ctx).execute_sync()

    assert client.chat.completions.create.called is own_key
    assert direct.called is not own_key
    assert sent["messages"] == [{"role": "user", "content": "hi"}]


def test_llm_eval_judge_byok_routing_and_non_byok_fallback_preserved():
    # 1. Non-BYOK path (api_key=None): existing fallback on 403/429 MUST stay unchanged.
    llm_non_byok = LLM.__new__(LLM)
    llm_non_byok.provider = "openai"
    llm_non_byok.model_name = "gpt-4o-mini"
    llm_non_byok.temperature = 0.0
    llm_non_byok.max_tokens = 128
    llm_non_byok.api_key = None
    llm_non_byok.org_id = "org-1"
    llm_non_byok.workspace_id = "ws-1"
    llm_non_byok.is_judge = True
    llm_non_byok.config = {}

    err_403 = RuntimeError("forbidden")
    err_403.status_code = 403
    err_403.body = {"error": {"type": "permission_error", "code": "org_mismatch"}}
    mock_gw = MagicMock()
    mock_gw.chat.completions.create.side_effect = err_403
    llm_non_byok._gateway_client = mock_gw
    llm_non_byok.GATEWAY_RETRY_BACKOFF = (0.0, 0.0, 0.0)

    # Must NOT raise on non-BYOK fallback path!
    assert (
        llm_non_byok._try_gateway_completion(
            {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}
        )
        is None
    )

    # 2. BYOK judge path: org_mismatch returns None (never guardrail refusal),
    # while guardrail_error (403) and org_budget_exceeded (429) propagate.
    llm_byok = LLM.__new__(LLM)
    llm_byok.provider = "openai"
    llm_byok.model_name = "gpt-4o-mini"
    llm_byok.temperature = 0.0
    llm_byok.max_tokens = 128
    llm_byok.api_key = "sk-judge-settings-key"
    llm_byok.org_id = "org-1"
    llm_byok.workspace_id = "ws-1"
    llm_byok.is_judge = True
    llm_byok.config = {"dataset_id": "ds-9", "run_id": "run-9"}
    llm_byok._gateway_client = None
    llm_byok._async_gateway_client = None

    gw_client = MagicMock()
    with (
        patch(
            "model_hub.services.gateway_provider_keys.lookup_gateway_provider_credential",
            return_value=(None, None),
        ),
        patch(
            "agentcc.services.platform_key.get_org_gateway_client",
            return_value=(gw_client, MagicMock()),
        ),
    ):
        # 403 org_mismatch -> returns None (NOT raised as guardrail refusal)
        gw_client.chat.completions.create.side_effect = err_403
        assert (
            llm_byok._try_gateway_completion(
                {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "hi"}],
                }
            )
            is None
        )

        # 403 guardrail_error -> MUST propagate
        err_gr = RuntimeError("blocked by guardrail")
        err_gr.status_code = 403
        err_gr.body = {"error": {"type": "guardrail_error", "code": "content_blocked"}}
        gw_client.chat.completions.create.side_effect = err_gr
        with pytest.raises(RuntimeError, match="blocked by guardrail"):
            llm_byok._try_gateway_completion(
                {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "hi"}],
                }
            )

        # 429 org_budget_exceeded -> MUST propagate
        err_budget = RuntimeError("budget exceeded")
        err_budget.status_code = 429
        err_budget.body = {
            "error": {"type": "rate_limit_error", "code": "org_budget_exceeded"}
        }
        gw_client.chat.completions.create.side_effect = err_budget
        with pytest.raises(RuntimeError, match="budget exceeded"):
            llm_byok._try_gateway_completion(
                {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "hi"}],
                }
            )


def test_llm_handler_and_provider_policy_forward_reasoning_effort_and_thinking():
    """Both LLMHandler and provider_policy.guarded_completion forward reasoning_effort
    and thinking (via extra_body) without mutating caller dicts.
    """
    ctx = _make_ctx(
        model="claude-3-7-sonnet-20250219",
        provider="anthropic",
        reasoning_effort="high",
        thinking_budget=2048,
    )
    handler = LLMHandler(ctx)

    # 1. LLMHandler.execute_sync forwards both reasoning_effort and thinking via extra_body.
    gw_client = MagicMock()
    gw_client.chat.completions.create.return_value = _fake_completion(
        "reasoned-ok", model="claude-3-7-sonnet-20250219"
    )
    with (
        patch(
            "agentcc.services.platform_key.get_org_gateway_client",
            return_value=(gw_client, MagicMock()),
        ),
        patch(
            "litellm.completion", side_effect=AssertionError("must not call litellm")
        ),
    ):
        resp = handler.execute_sync(streaming=False)

    assert resp.response == "reasoned-ok"
    gw_client.chat.completions.create.assert_called_once()
    llm_kwargs = gw_client.chat.completions.create.call_args.kwargs
    assert llm_kwargs["reasoning_effort"] == "high"
    assert llm_kwargs["extra_body"] == {
        "thinking": {"type": "enabled", "budget_tokens": 2048}
    }

    # 2. LLMHandler._build_gateway_kwargs merges thinking into existing extra_body without mutating caller dicts.
    caller_extra = {"provider_opt": "keep-me"}
    caller_thinking = {"type": "enabled", "budget_tokens": 1024}
    payload = {
        "model": "claude-3-7-sonnet-20250219",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "medium",
        "thinking": caller_thinking,
        "extra_body": caller_extra,
    }
    built = handler._build_gateway_kwargs(payload, stream=False)
    assert built["reasoning_effort"] == "medium"
    assert built["extra_body"] == {
        "provider_opt": "keep-me",
        "thinking": {"type": "enabled", "budget_tokens": 1024},
    }
    assert caller_extra == {"provider_opt": "keep-me"}
    built["extra_body"]["thinking"]["budget_tokens"] = 9999
    assert caller_thinking == {"type": "enabled", "budget_tokens": 1024}

    # 3. provider_policy.guarded_completion forwards reasoning_effort and thinking (merging extra_body safely).
    exp_client = MagicMock()
    exp_client.chat.completions.create.return_value = _fake_completion(
        "exp-reasoned-ok", model="claude-3-7-sonnet-20250219"
    )
    exp_caller_extra = {"custom_flag": True}
    exp_caller_thinking = {"type": "enabled", "budget_tokens": 4096}
    exp_payload = {
        "model": "claude-3-7-sonnet-20250219",
        "messages": [{"role": "user", "content": "solve"}],
        "organization_id": "00000000-0000-0000-0000-000000000001",
        "api_key": "sk-exp-settings-key",
        "provider": "anthropic",
        "reasoning_effort": "high",
        "thinking": exp_caller_thinking,
        "extra_body": exp_caller_extra,
    }
    with (
        patch(
            "agentcc.services.platform_key.get_org_gateway_client",
            return_value=(exp_client, MagicMock()),
        ),
        patch(
            "model_hub.utils.model_endpoints.guarded_completion",
            side_effect=AssertionError("must not fall back to direct provider"),
            create=True,
        ),
    ):
        exp_resp = provider_policy.guarded_completion(exp_payload)

    assert exp_resp.choices[0].message.content == "exp-reasoned-ok"
    exp_client.chat.completions.create.assert_called_once()
    exp_kwargs = exp_client.chat.completions.create.call_args.kwargs
    assert exp_kwargs["reasoning_effort"] == "high"
    assert exp_kwargs["extra_body"] == {
        "custom_flag": True,
        "thinking": {"type": "enabled", "budget_tokens": 4096},
    }
    assert exp_caller_extra == {"custom_flag": True}
    exp_kwargs["extra_body"]["thinking"]["budget_tokens"] = 1
    assert exp_caller_thinking == {"type": "enabled", "budget_tokens": 4096}


@pytest.mark.parametrize(
    "status_code,err_type,err_code",
    [
        (503, "guardrail", "guardrail_unavailable"),
        (503, "server_error", "budget_state_unavailable"),
        (402, "invalid_request_error", "call_cap_unenforceable"),
    ],
)
def test_fail_closed_gateway_policy_refusals_do_not_fall_back(
    status_code, err_type, err_code
):
    """These refusals MUST propagate without direct fallback."""
    err = RuntimeError(f"fail-closed {err_code}")
    err.status_code = status_code
    err.body = {"error": {"type": err_type, "code": err_code}}
    if err_code == "budget_state_unavailable":
        err.body["error"]["metadata"] = {"reason": "spend_not_read"}

    gw_client = MagicMock()
    gw_client.chat.completions.create.side_effect = err

    handler = LLMHandler(_make_ctx())
    with (
        patch(
            "agentcc.services.platform_key.get_org_gateway_client",
            return_value=(gw_client, MagicMock()),
        ),
        patch("litellm.completion", side_effect=AssertionError("must not fall back")),
    ):
        with pytest.raises(RuntimeError, match=err_code):
            handler.execute_sync(streaming=False)

    exp_payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hi"}],
        "organization_id": "00000000-0000-0000-0000-000000000001",
        "api_key": "sk-exp-key",
        "provider": "openai",
    }
    with (
        patch(
            "agentcc.services.platform_key.get_org_gateway_client",
            return_value=(gw_client, MagicMock()),
        ),
        patch(
            "model_hub.utils.model_endpoints.guarded_completion",
            side_effect=AssertionError("must not fall back"),
            create=True,
        ),
    ):
        with pytest.raises(RuntimeError, match=err_code):
            provider_policy.guarded_completion(exp_payload)


# ---------------------------------------------------------------------------
# REAL `go build` GATEWAY SUBPROCESS REGRESSION TEST
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_stub_upstream():
    """Real HTTP OpenAI-compatible stub upstream supporting non-stream and SSE streaming."""
    lock = threading.Lock()
    calls: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"object":"list","data":[{"id":"gpt-4o-mini"}]}')

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw.decode("utf-8"))
            with lock:
                calls.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization", ""),
                        "provider_key_hdr": self.headers.get(PROVIDER_KEY_HEADER, ""),
                        "body": body,
                    }
                )
            prompt_text = ""
            msgs = body.get("messages") or []
            if msgs:
                prompt_text = str(msgs[-1].get("content", ""))

            # Use high token counts for budget-test prompts so $0.0001 org hard
            # budget trips deterministically after the first call.
            prompt_tokens = 25000 if "BUDGET_HEAVY" in prompt_text else 12
            completion_tokens = 5000 if "BUDGET_HEAVY" in prompt_text else 6

            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk1 = {
                    "id": "chatcmpl-stream-1",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": body.get("model", "gpt-4o-mini"),
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "content": "playground-stream-ok",
                            },
                            "finish_reason": None,
                        }
                    ],
                }
                chunk2 = {
                    "id": "chatcmpl-stream-1",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": body.get("model", "gpt-4o-mini"),
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": prompt_tokens + completion_tokens,
                    },
                }
                self.wfile.write(f"data: {json.dumps(chunk1)}\n\n".encode())
                self.wfile.write(f"data: {json.dumps(chunk2)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            resp = {
                "id": f"chatcmpl-{len(calls)}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body.get("model", "gpt-4o-mini"),
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": f"echo:{prompt_text}",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            }
            payload = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, calls, lock


def _start_log_receiver():
    """Capture gateway LogFlusher batches over HTTP."""
    lock = threading.Lock()
    batches: list[dict] = []
    raw_payloads: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            from datetime import datetime

            # The spend of the period that the gateway asks for: it holds a
            # hard budget until it has it.
            query = parse_qs(urlsplit(self.path).query)
            period = query.get("period", ["monthly"])[0]
            start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            if period == "monthly":
                start = start.replace(day=1)
            body = json.dumps(
                {
                    "status": True,
                    "result": {
                        "period": period,
                        "period_start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "orgs": {},
                        "next_cursor": "",
                    },
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            with lock:
                raw_payloads.append(raw)
                try:
                    batches.append(json.loads(raw))
                except json.JSONDecodeError:
                    pass
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, batches, raw_payloads, lock


@pytest.mark.django_db
@override_settings(
    SECRET_KEY="real-gw-test-secret-key",
    INTEGRATION_ENCRYPTION_KEY="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
)
def test_real_go_gateway_25_row_byok_settings_guardrail_budget_isolation_no_leak(
    tmp_path: Path, monkeypatch
):
    go_bin = shutil.which("go")
    if not go_bin:
        pytest.skip("go toolchain not installed")

    repo_root = Path(__file__).resolve().parents[3]
    gw_dir = repo_root / "agentcc-gateway"
    if not (gw_dir / "cmd" / "agentcc").is_dir():
        pytest.skip("agentcc-gateway directory not present")

    # 1. Compile the real Go gateway binary.
    built_binary = tmp_path / "agentcc-gateway-test"
    build = subprocess.run(
        [go_bin, "build", "-o", str(built_binary), "./cmd/agentcc"],
        cwd=str(gw_dir),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert build.returncode == 0, f"go build failed:\n{build.stderr}"

    # 2. Start stub upstream and control-plane log receiver.
    upstream_srv, upstream_calls, upstream_lock = _start_stub_upstream()
    log_srv, log_batches, log_raw_payloads, log_lock = _start_log_receiver()

    pub_port = _free_port()
    int_port = _free_port()
    admin_token = "test-admin-token-real-gateway-0123456789abcdef"
    webhook_secret = "test-webhook-secret-real-gateway-0123456789ab"

    cfg_path = tmp_path / "gateway.yaml"
    cfg_path.write_text(
        f"""
server:
  host: "127.0.0.1"
  port: {pub_port}
security:
  internal_listen_addr: "127.0.0.1:{int_port}"
admin:
  token: "{admin_token}"
auth:
  enabled: true
control_plane:
  url: "http://127.0.0.1:{log_srv.server_port}"
  webhook_secret: "{webhook_secret}"
  sync_on_startup: false
logging:
  request_logging:
    enabled: true
    include_bodies: true
guardrails:
  enabled: true
budgets:
  enabled: true
org_providers:
  allow_private_urls: true
providers:
  openai:
    base_url: "http://127.0.0.1:{upstream_srv.server_port}/v1"
    api_key: "sk-operator-never-must-be-used"
    api_format: "openai"
    models: ["gpt-4o-mini"]
    auto_discover: false
""",
        encoding="utf-8",
    )

    gw_proc = subprocess.Popen(
        [str(built_binary), "-config", str(cfg_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    gw_logs: list[str] = []

    def _drain_logs():
        assert gw_proc.stdout is not None
        for line in gw_proc.stdout:
            gw_logs.append(line)

    log_thread = threading.Thread(target=_drain_logs, daemon=True)
    log_thread.start()

    try:
        # Wait for gateway health endpoint.
        ready = False
        for _ in range(100):
            try:
                r = httpx.get(f"http://127.0.0.1:{pub_port}/healthz", timeout=0.5)
                if r.status_code == 200:
                    # Also complete initial empty key sync so /readyz exits startup wait.
                    sr = httpx.post(
                        f"http://127.0.0.1:{pub_port}/-/keys/sync",
                        headers={"Authorization": f"Bearer {admin_token}"},
                        json={"keys": []},
                        timeout=1.0,
                    )
                    if sr.status_code == 200:
                        ready = True
                        break
            except Exception:
                pass
            time.sleep(0.1)
        assert ready, "real gateway did not become healthy:\n" + "".join(gw_logs)

        # Point Django gateway admin + internal URLs at the real gateway subprocess.
        internal_url = f"http://127.0.0.1:{int_port}"
        public_url = f"http://127.0.0.1:{pub_port}"
        monkeypatch.setenv("AGENTCC_GATEWAY_INTERNAL_URL", internal_url)
        monkeypatch.setenv("AGENTCC_ADMIN_URL", public_url)
        monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", admin_token)
        monkeypatch.setattr(gw_client_mod, "AGENTCC_GATEWAY_INTERNAL_URL", internal_url)
        monkeypatch.setattr(gw_client_mod, "AGENTCC_ADMIN_URL", public_url)
        monkeypatch.setattr(gw_client_mod, "AGENTCC_ADMIN_TOKEN", admin_token)
        monkeypatch.setattr(gw_client_mod, "_client", None, raising=False)

        org_a = Organization.objects.create(name="Real GW Org A")
        org_b = Organization.objects.create(name="Real GW Org B")

        org_a_gw_key = "sk-org-a-gw-byok-secret-111122223333"
        org_a_settings_key = "sk-org-a-settings-secret-999988887777"
        org_b_gw_key = "sk-org-b-gw-byok-secret-444455556666"

        # Push org configs via real admin API:
        # Org A: Gateway BYOK provider + deny-regex guardrail
        # Org B: Gateway BYOK provider + tiny hard budget ($0.0001)
        admin_hdrs = {"Authorization": f"Bearer {admin_token}"}
        r_cfg_a = httpx.put(
            f"{public_url}/-/orgs/{org_a.id}/config",
            headers=admin_hdrs,
            json={
                "providers": {
                    "openai": {
                        "enabled": True,
                        "api_key": org_a_gw_key,
                        "models": ["gpt-4o-mini"],
                    }
                },
                "guardrails": {
                    "checks": {
                        "keyword-blocklist": {
                            "enabled": True,
                            "action": "block",
                            "config": {"patterns": ["DENY_ME_REGEX_99"]},
                        }
                    }
                },
            },
            timeout=5.0,
        )
        assert r_cfg_a.status_code == 200, r_cfg_a.text

        r_cfg_b = httpx.put(
            f"{public_url}/-/orgs/{org_b.id}/config",
            headers=admin_hdrs,
            json={
                "providers": {
                    "openai": {
                        "enabled": True,
                        "api_key": org_b_gw_key,
                        "models": ["gpt-4o-mini"],
                    }
                },
                "budgets": {
                    "enabled": True,
                    "org_limit": 0.0001,
                    "org_period": "daily",
                    "hard_limit": True,
                },
            },
            timeout=5.0,
        )
        assert r_cfg_b.status_code == 200, r_cfg_b.text

        # Provision org-bound platform keys on the REAL gateway via Django service!
        plat_a, raw_plat_a = get_or_provision_org_platform_key(org_a)
        plat_b, raw_plat_b = get_or_provision_org_platform_key(org_b)
        assert plat_a.is_platform_key is True
        assert plat_b.is_platform_key is True

        # --- AC1a: 25-row Run prompt column on Gateway BYOK key ---
        with patch(
            "litellm.completion", side_effect=AssertionError("must use gateway")
        ):
            for row_i in range(25):
                ctx = ModelHandlerContext(
                    model="gpt-4o-mini",
                    messages=[{"role": "user", "content": f"gw-byok-row-{row_i}"}],
                    organization_id=str(org_a.id),
                    workspace_id="ws-byok-1",
                    provider="openai",
                    api_key=org_a_gw_key,
                    uses_saved_provider_key=False,
                    uses_gateway_provider_key=True,
                    dataset_id="ds-byok-25",
                    run_id="run-byok-25",
                    run_type="dataset_column",
                    source="run_prompt",
                )
                resp = LLMHandler(ctx).execute_sync(streaming=False)
                assert resp.response == f"echo:gw-byok-row-{row_i}"

        with upstream_lock:
            byok_auths = [c["auth"] for c in upstream_calls[:25]]
        assert all(a == f"Bearer {org_a_gw_key}" for a in byok_auths)

        # --- AC1b: 25-row Run prompt column on Settings > AI Providers key ---
        with patch(
            "litellm.completion", side_effect=AssertionError("must use gateway")
        ):
            for row_i in range(25):
                ctx = ModelHandlerContext(
                    model="gpt-4o-mini",
                    messages=[{"role": "user", "content": f"settings-row-{row_i}"}],
                    organization_id=str(org_a.id),
                    workspace_id="ws-settings-1",
                    provider="openai",
                    api_key=org_a_settings_key,
                    uses_saved_provider_key=True,
                    uses_gateway_provider_key=False,
                    dataset_id="ds-settings-25",
                    run_id="run-settings-25",
                    run_type="dataset_column",
                    source="run_prompt",
                )
                resp = LLMHandler(ctx).execute_sync(streaming=False)
                assert resp.response == f"echo:settings-row-{row_i}"

        with upstream_lock:
            settings_calls = upstream_calls[25:50]
        assert len(settings_calls) == 25
        assert all(c["auth"] == f"Bearer {org_a_settings_key}" for c in settings_calls)
        assert all(c["provider_key_hdr"] == "" for c in settings_calls)

        # --- AC2: Eval judge, Experiment prompt, and Prompt Playground streaming ---
        # Eval judge (sync + async) on Settings key
        judge = LLM.__new__(LLM)
        judge.provider = "openai"
        judge.model_name = "gpt-4o-mini"
        judge.temperature = 0.0
        judge.max_tokens = 128
        judge.api_key = org_a_settings_key
        judge.org_id = str(org_a.id)
        judge.workspace_id = "ws-judge"
        judge.is_judge = True
        judge.config = {"dataset_id": "ds-judge", "run_id": "run-judge"}
        judge._gateway_client = None
        judge._async_gateway_client = None

        with patch(
            "model_hub.services.gateway_provider_keys.lookup_gateway_provider_credential",
            return_value=(None, None),
        ):
            j_sync = judge._try_gateway_completion(
                {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "judge-sync"}],
                }
            )
            assert j_sync is not None
            assert j_sync.choices[0].message.content == "echo:judge-sync"

            from asgiref.sync import async_to_sync

            j_async = async_to_sync(judge._try_gateway_completion_async)(
                {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "judge-async"}],
                }
            )
            assert j_async is not None
            assert j_async.choices[0].message.content == "echo:judge-async"

        # Experiment prompt (guarded_completion)
        exp_resp = provider_policy.guarded_completion(
            {
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "exp-row-1"}],
                "organization_id": str(org_a.id),
                "workspace_id": "ws-exp",
                "dataset_id": "ds-exp",
                "run_id": "exp-1",
                "api_key": org_a_settings_key,
                "provider": "openai",
            }
        )
        assert exp_resp.choices[0].message.content == "echo:exp-row-1"

        # Prompt Playground streaming
        pg_ctx = ModelHandlerContext(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "playground-hi"}],
            organization_id=str(org_a.id),
            workspace_id="ws-pg",
            provider="openai",
            api_key=org_a_settings_key,
            uses_saved_provider_key=True,
            uses_gateway_provider_key=False,
            template_id="tpl-pg-1",
            run_id="exec-pg-1",
            run_type="run_prompt",
            source="prompt_playground",
            ws_manager=MagicMock(is_streaming_stopped=MagicMock(return_value=False)),
        )
        with patch(
            "litellm.completion", side_effect=AssertionError("must use gateway")
        ):
            pg_resp = LLMHandler(pg_ctx).execute_sync(streaming=True)
        assert pg_resp.response == "playground-stream-ok"

        # --- AC3a: Org deny-regex guardrail refuses marked row (403, no fallback) ---
        blocked_ctx = ModelHandlerContext(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "please process DENY_ME_REGEX_99"}],
            organization_id=str(org_a.id),
            workspace_id="ws-byok-1",
            provider="openai",
            api_key=org_a_settings_key,
            uses_saved_provider_key=True,
            uses_gateway_provider_key=False,
            dataset_id="ds-byok-25",
            run_id="run-byok-25",
            source="run_prompt",
        )
        with patch(
            "litellm.completion", side_effect=AssertionError("must not fall back")
        ):
            with pytest.raises(Exception) as gr_exc:
                LLMHandler(blocked_ctx).execute_sync(streaming=False)
        assert getattr(gr_exc.value, "status_code", None) == 403

        # --- AC3b: Org hard budget refuses calls past limit (429, no fallback) ---
        budget_ctx = ModelHandlerContext(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "BUDGET_HEAVY call"}],
            organization_id=str(org_b.id),
            workspace_id="ws-b",
            provider="openai",
            api_key=org_b_gw_key,
            uses_saved_provider_key=False,
            uses_gateway_provider_key=True,
            dataset_id="ds-budget",
            run_id="run-budget",
            source="run_prompt",
        )
        with patch(
            "litellm.completion", side_effect=AssertionError("must not fall back")
        ):
            # First call spends > $0.0001; subsequent call is refused with 429 org_budget_exceeded!
            first = LLMHandler(budget_ctx).execute_sync(streaming=False)
            assert first.response == "echo:BUDGET_HEAVY call"
            with pytest.raises(Exception) as budget_exc:
                LLMHandler(budget_ctx).execute_sync(streaming=False)
        assert getattr(budget_exc.value, "status_code", None) == 429

        # --- Security: Org isolation (403 org_mismatch) + Public port header refusal ---
        r_cross = httpx.post(
            f"{internal_url}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {raw_plat_a}",
                "X-Org-Id": str(org_b.id),
                PROVIDER_KEY_HEADER: org_a_settings_key,
            },
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "cross"}],
            },
            timeout=5.0,
        )
        assert r_cross.status_code == 403
        assert "org_mismatch" in r_cross.text

        r_pub = httpx.post(
            f"{public_url}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {raw_plat_a}",
                "X-Org-Id": str(org_a.id),
                PROVIDER_KEY_HEADER: org_a_settings_key,
            },
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "pub"}],
            },
            timeout=5.0,
        )
        assert r_pub.status_code == 400
        assert "provider_key_header_not_allowed" in r_pub.text

        # Trigger graceful gateway shutdown so LogFlusher flushes all buffered records!
        gw_proc.terminate()
        gw_proc.wait(timeout=15)
        log_thread.join(timeout=5)

        # Ingest all flushed gateway log batches into Django AgentccRequestLog with zero double charge!
        with (
            patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False),
            patch("ee.usage.services.emitter.emit") as mock_emit,
        ):
            with log_lock:
                captured_batches = list(log_batches)
                captured_raw = "\n".join(log_raw_payloads)
            for batch_payload in captured_batches:
                entries = (
                    batch_payload.get("logs")
                    if isinstance(batch_payload, dict)
                    else batch_payload
                )
                if not entries:
                    continue
                log_ingestion.ingest_request_logs(entries)

        # Verify zero double charge across ALL platform-routed calls!
        mock_emit.assert_not_called()

        # Verify 25 Gateway BYOK rows + 25 Settings rows + judge + experiment + playground rows in AgentccRequestLog!
        org_a_logs = list(AgentccRequestLog.objects.filter(organization=org_a))
        byok_rows = [
            r
            for r in org_a_logs
            if (r.metadata or {}).get("dataset_id") == "ds-byok-25"
        ]
        settings_rows = [
            r
            for r in org_a_logs
            if (r.metadata or {}).get("dataset_id") == "ds-settings-25"
        ]
        judge_rows = [
            r for r in org_a_logs if (r.metadata or {}).get("dataset_id") == "ds-judge"
        ]
        exp_rows = [
            r for r in org_a_logs if (r.metadata or {}).get("dataset_id") == "ds-exp"
        ]
        pg_rows = [
            r for r in org_a_logs if (r.metadata or {}).get("template_id") == "tpl-pg-1"
        ]

        assert len(byok_rows) >= 25
        assert len(settings_rows) == 25
        assert len(judge_rows) == 2
        assert len(exp_rows) == 1
        assert len(pg_rows) == 1
        assert all((r.metadata or {}).get("run_id") == "run-byok-25" for r in byok_rows)
        assert all(
            (r.metadata or {}).get("run_id") == "run-settings-25" for r in settings_rows
        )

        # Verify ZERO provider key leakage in gateway stdout/stderr, flushed payloads, or DB rows!
        all_gw_stdout = "".join(gw_logs)
        assert org_a_settings_key not in all_gw_stdout
        assert org_a_settings_key not in captured_raw
        assert org_a_gw_key not in all_gw_stdout
        assert org_a_gw_key not in captured_raw
        for row in org_a_logs:
            serialized = json.dumps(
                {
                    "metadata": row.metadata,
                    "headers": row.request_headers,
                    "error": row.error_message,
                }
            )
            assert org_a_settings_key not in serialized
            assert org_a_gw_key not in serialized
    finally:
        if gw_proc.poll() is None:
            gw_proc.kill()
            gw_proc.wait(timeout=5)
        upstream_srv.shutdown()
        log_srv.shutdown()
