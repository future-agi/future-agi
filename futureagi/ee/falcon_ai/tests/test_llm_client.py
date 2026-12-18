"""Tests for FalconLLMClient default settings.

Regression coverage for TH-4501: the default ``max_tokens`` must be large
enough that tool-call arguments carrying long user prompts (for example
``create_agent_definition(description=<10K-character prompt>)``) are not
truncated mid-string because the model ran out of output budget.
"""

import contextlib
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest

from ee.falcon_ai.context_manager import ContextManager
from ee.falcon_ai.llm_client import FalconLLMClient

FALCON_ENV_KEYS = [
    "FALCON_AI_MAX_TOKENS",
    "FALCON_AI_TEMPERATURE",
    "FALCON_AI_PROVIDER",
    "FALCON_AI_MODEL",
    "FALCON_AI_EXTENDED_THINKING",
]


def _clear_env():
    """Return an environ dict with no FALCON_AI_* leakage from host/container."""
    return {"ANTHROPIC_API_KEY": "test-key"}


class ManagedTransportTests(unittest.IsolatedAsyncioTestCase):
    def test_turing_default_uses_agentcc_container_port(self):
        with mock.patch.dict(
            "os.environ",
            {"AGENTCC_INTERNAL_API_KEY": "test-key"},
            clear=True,
        ):
            client = FalconLLMClient(provider="turing_large")

        self.assertEqual(client.api_url, "http://agentcc-gateway:8080")

    async def test_summary_uses_managed_gateway_for_default_client(self):
        response = {
            "choices": [{"message": {"content": "summary"}}],
        }
        with (
            mock.patch.dict("os.environ", _clear_env(), clear=True),
            mock.patch(
                "ee.licensing.managed_ai.chat_completion",
                return_value=response,
            ) as managed_call,
            mock.patch("ee.falcon_ai.llm_client.httpx.AsyncClient") as direct_client,
        ):
            client = FalconLLMClient()
            result = await client.generate_summary("Summarize", "conversation")

        self.assertEqual(result, "summary")
        self.assertEqual(managed_call.call_args.args[0]["model"], "falcon_ai")
        direct_client.assert_not_called()


# Compaction summaries ask for a 60 s read timeout; the managed transports
# default to 30 s (self-hosted) and 300 s (cloud) when it is not forwarded.
SUMMARY_READ_TIMEOUT = 60.0


def _gateway_first_byte_after(seconds):
    """Fake ``httpx.post``: answers if the read timeout outlasts ``seconds``."""
    seen_timeouts = []

    def fake_post(url, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        if kwargs["timeout"] < seconds:
            raise httpx.ReadTimeout("simulated read timeout")
        response = mock.MagicMock(status_code=200, headers={})
        response.json.return_value = {"choices": [{"message": {"content": "summary"}}]}
        return response

    return fake_post, seen_timeouts


@contextlib.contextmanager
def _managed_route(route, fake_post):
    cloud = route == "cloud"
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            mock.patch(
                "ee.usage.deployment.DeploymentMode.is_cloud", return_value=cloud
            )
        )
        if cloud:
            stack.enter_context(
                mock.patch(
                    "ee.usage.services.gateway_llm_client._get_setting",
                    side_effect=lambda name, default="": {
                        "AGENTCC_INTERNAL_API_KEY": "internal-key",
                    }.get(name, default),
                )
            )
        else:
            stack.enter_context(
                mock.patch(
                    "ee.licensing.activation_client._require_service_token",
                    return_value=SimpleNamespace(
                        gateway_url="https://gateway.example",
                        access_token="service-token",
                    ),
                )
            )
        stack.enter_context(mock.patch("httpx.post", side_effect=fake_post))
        yield


def _inline_sync_to_async(fn, **_kwargs):
    async def _run(*args):
        return fn(*args)

    return _run


async def _compact(route, gateway_delay):
    fake_post, seen_timeouts = _gateway_first_byte_after(gateway_delay)
    with mock.patch.dict("os.environ", _clear_env(), clear=True):
        client = FalconLLMClient()
    conversation = SimpleNamespace(id="conv-1", context_summary="", total_tokens=0)
    history = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i}"}
        for i in range(20)
    ]
    manager = ContextManager()
    with (
        _managed_route(route, fake_post),
        mock.patch(
            "ee.falcon_ai.context_manager.database_sync_to_async",
            new=_inline_sync_to_async,
        ),
        mock.patch.object(ContextManager, "_save_compaction") as save,
    ):
        _, compacted = await manager.compact_if_needed(conversation, history, client)
    return history, compacted, conversation, save, seen_timeouts


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["cloud", "self_hosted"])
async def test_managed_summary_uses_its_read_timeout_and_is_saved(route):
    history, compacted, conversation, save, seen_timeouts = await _compact(
        route, gateway_delay=40.0
    )

    assert seen_timeouts == [SUMMARY_READ_TIMEOUT]
    assert conversation.context_summary == "summary"
    save.assert_called_once()
    assert save.call_args.args[:2] == ("conv-1", "summary")
    assert compacted == history[-ContextManager.KEEP_RECENT_MESSAGES :]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["cloud", "self_hosted"])
async def test_stalled_managed_summary_falls_back_after_its_read_timeout(route):
    history, compacted, conversation, save, seen_timeouts = await _compact(
        route, gateway_delay=90.0
    )

    assert seen_timeouts == [SUMMARY_READ_TIMEOUT]
    assert conversation.context_summary == ""
    save.assert_not_called()
    assert compacted == history


class MaxTokensDefaultTests(unittest.TestCase):
    """TH-4501: default max_tokens must fit long tool-call arguments."""

    def test_default_is_at_least_16k(self):
        with mock.patch.dict("os.environ", _clear_env(), clear=True):
            client = FalconLLMClient(provider="anthropic")
        self.assertGreaterEqual(
            client.max_tokens,
            16384,
            "max_tokens default would truncate long tool arguments "
            "(e.g. create_agent_definition with a long prompt). "
            "TH-4501 requires >= 16384.",
        )

    def test_env_override_wins_when_higher(self):
        env = _clear_env() | {"FALCON_AI_MAX_TOKENS": "32768"}
        with mock.patch.dict("os.environ", env, clear=True):
            client = FalconLLMClient(provider="anthropic")
        self.assertEqual(client.max_tokens, 32768)

    def test_env_override_wins_when_lower(self):
        # Deployment-level override still respected even if lower — callers
        # explicitly set this. Kept for backwards-compat with existing envs.
        env = _clear_env() | {"FALCON_AI_MAX_TOKENS": "2048"}
        with mock.patch.dict("os.environ", env, clear=True):
            client = FalconLLMClient(provider="anthropic")
        self.assertEqual(client.max_tokens, 2048)

    def test_constructor_arg_wins_over_env(self):
        env = _clear_env() | {"FALCON_AI_MAX_TOKENS": "8192"}
        with mock.patch.dict("os.environ", env, clear=True):
            client = FalconLLMClient(provider="anthropic", max_tokens=40000)
        self.assertEqual(client.max_tokens, 40000)


class GatewayUrlDefaultTests(unittest.TestCase):
    """The gateway listens on 8080 inside the network; compose publishes it on
    host port 8090, which is refused container-to-container."""

    def test_gateway_providers_default_to_the_in_network_port(self):
        for provider in ("vertex_ai", "turing_small"):
            with self.subTest(provider=provider):
                with mock.patch.dict("os.environ", _clear_env(), clear=True):
                    client = FalconLLMClient(provider=provider)
                self.assertEqual(client.api_url, "http://agentcc-gateway:8080")


class SummaryTruncationTests(unittest.IsolatedAsyncioTestCase):
    async def test_summary_retries_with_higher_cap_when_truncated(self):
        responses = [
            {
                "choices": [
                    {
                        "message": {"content": "cut off..."},
                        "finish_reason": "length",
                    }
                ]
            },
            {
                "choices": [
                    {
                        "message": {"content": "complete summary"},
                        "finish_reason": "stop",
                    }
                ]
            },
        ]
        with (
            mock.patch.dict("os.environ", _clear_env(), clear=True),
            mock.patch(
                "ee.licensing.managed_ai.chat_completion",
                side_effect=responses,
            ) as managed_call,
        ):
            client = FalconLLMClient()
            result = await client.generate_summary("Summarize", "conversation")

        self.assertEqual(result, "complete summary")
        self.assertEqual(managed_call.call_count, 2)
        self.assertEqual(managed_call.call_args_list[0].args[0]["max_tokens"], 2048)
        self.assertEqual(managed_call.call_args_list[1].args[0]["max_tokens"], 4096)

    async def test_summary_returns_empty_if_still_truncated_so_history_is_kept(self):
        truncated = {
            "choices": [
                {
                    "message": {"content": "still cut off..."},
                    "finish_reason": "length",
                }
            ]
        }
        with (
            mock.patch.dict("os.environ", _clear_env(), clear=True),
            mock.patch(
                "ee.licensing.managed_ai.chat_completion",
                side_effect=[truncated, truncated],
            ) as managed_call,
        ):
            client = FalconLLMClient()
            result = await client.generate_summary("Summarize", "conversation")

        self.assertEqual(result, "")
        self.assertEqual(managed_call.call_count, 2)

    async def test_anthropic_direct_checks_stop_reason_max_tokens(self):
        first = mock.MagicMock()
        first.raise_for_status = mock.MagicMock()
        first.json.return_value = {
            "content": [{"type": "text", "text": "partial"}],
            "stop_reason": "max_tokens",
        }
        second = mock.MagicMock()
        second.raise_for_status = mock.MagicMock()
        second.json.return_value = {
            "content": [{"type": "text", "text": "full summary"}],
            "stop_reason": "end_turn",
        }
        http_client = mock.AsyncMock()
        http_client.post = mock.AsyncMock(side_effect=[first, second])
        cm = mock.AsyncMock()
        cm.__aenter__.return_value = http_client

        with (
            mock.patch.dict("os.environ", _clear_env(), clear=True),
            mock.patch("ee.falcon_ai.llm_client.httpx.AsyncClient", return_value=cm),
        ):
            client = FalconLLMClient(provider="anthropic")
            client.use_managed_gateway = False
            result = await client.generate_summary("Summarize", "conversation")

        self.assertEqual(result, "full summary")
        self.assertEqual(http_client.post.await_count, 2)
        self.assertEqual(
            http_client.post.await_args_list[0].kwargs["json"]["max_tokens"], 2048
        )
        self.assertEqual(
            http_client.post.await_args_list[1].kwargs["json"]["max_tokens"], 4096
        )
