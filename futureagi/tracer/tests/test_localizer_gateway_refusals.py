"""A pre-dispatch gateway refusal (400/401/413/429) generates no tokens, so
it is a known zero.

The SDK retries a refused completion. A localization whose refused requests
were retried to success is priced from its known usage, and a lone refusal
spends nothing known; neither leaves the task's spend UNKNOWN. A gateway or
transport failure (5xx), a request the gateway timed out (408), or a 403
(an output guardrail withholding an answer the provider already generated;
see test_localizer_gateway_post_provider_refusals.py) may have consumed
tokens and stays unknown.
"""
import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from aiohttp import web

from ee.evals.localizer.agentcc_transport import GatewayConfig
from ee.tests.test_localizer_claude_harness import localizer, server
from model_hub.services.localization_errors import LocalizationFailure
from model_hub.tasks.user_evaluation import _task_localizer_amount

USAGE = {"input_tokens": 1000, "output_tokens": 100}


def _reply(status, streaming):
    if status >= 400:
        return web.json_response(
            {"type": "error", "error": {"type": "rate_limit_error"}}, status=status
        )
    if not streaming:
        return web.json_response({"usage": USAGE})
    events = [
        {"type": "message_start", "message": {"usage": {
            "input_tokens": USAGE["input_tokens"], "output_tokens": 0,
        }}},
        {"type": "message_delta", "usage": {"output_tokens": USAGE["output_tokens"]}},
        {"type": "message_stop"},
    ]
    return web.Response(
        content_type="text/event-stream",
        text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
    )


async def _localize(monkeypatch, statuses, streaming=False):
    """Run a localization whose SDK sends one completion per gateway status,
    as the SDK retries a refused completion, then stops at its turn limit."""
    sdk = pytest.importorskip("claude_agent_sdk")

    class RetryingClient:
        def __init__(self, options):
            self.env = options.env

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def query(self, prompt):
            async with httpx.AsyncClient(
                base_url=self.env["ANTHROPIC_BASE_URL"],
                trust_env=False,
                headers={"Authorization": "Bearer " + self.env["ANTHROPIC_AUTH_TOKEN"]},
            ) as client:
                for status in statuses:
                    response = await client.post("/v1/messages", json={})
                    assert response.status_code == status

        async def receive_response(self):
            yield SimpleNamespace(subtype="error_max_turns")

    monkeypatch.setattr(sdk, "ClaudeSDKClient", RetryingClient)
    monkeypatch.setattr(sdk, "ResultMessage", SimpleNamespace)
    replies = iter(statuses)

    async def gateway(request):
        return _reply(next(replies), streaming)

    el = localizer()
    async with server(gateway) as url:
        with pytest.raises(LocalizationFailure):
            await el._run(GatewayConfig(url, "unused"))
    return el


@pytest.mark.parametrize("streaming", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("refusal", [429, 400])
async def test_a_refused_request_retried_to_success_is_priced_as_known(
    monkeypatch, streaming, refusal
):
    retried = await _localize(monkeypatch, [refusal, 200], streaming)
    direct = await _localize(monkeypatch, [200], streaming)

    assert retried.cost["requests"] == 2
    assert retried.cost["usage_complete"] is True
    assert retried.cost["token_usage"] == {"prompt_tokens": 1000, "completion_tokens": 100}
    amount = _task_localizer_amount(retried)
    assert amount is not None and amount > 0
    assert amount == _task_localizer_amount(direct)


@pytest.mark.parametrize("refusal", [400, 401, 413, 429])
async def test_a_lone_refused_request_spends_a_known_zero(monkeypatch, refusal):
    refused = await _localize(monkeypatch, [refusal])

    assert refused.cost["requests"] == 1
    assert refused.cost["usage_complete"] is True
    assert _task_localizer_amount(refused) == Decimal("0")


@pytest.mark.parametrize("failure", [408, 500, 502, 503, 529])
async def test_a_gateway_failure_still_leaves_usage_unknown(monkeypatch, failure):
    failed = await _localize(monkeypatch, [failure, 200])

    assert failed.cost["requests"] == 2
    assert failed.cost["usage_complete"] is False
    assert _task_localizer_amount(failed) is None
