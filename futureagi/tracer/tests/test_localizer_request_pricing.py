"""Task USD depends on every completion, not just summed gateway counters."""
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


@pytest.mark.parametrize("streaming", [False, True], ids=["json", "sse"])
async def test_complete_and_partial_requests_with_identical_totals(monkeypatch, streaming):
    sdk = pytest.importorskip("claude_agent_sdk")

    class TwoTurnClient:
        def __init__(self, options):
            self.env = options.env

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def query(self, prompt):
            async with httpx.AsyncClient(base_url=self.env['ANTHROPIC_BASE_URL'], trust_env=False,
                                         headers={'Authorization': 'Bearer ' + self.env['ANTHROPIC_AUTH_TOKEN']}) as client:
                for path in ('/v1/messages/count_tokens', '/v1/messages', '/v1/messages'):
                    (await client.post(path, json={})).raise_for_status()

        async def receive_response(self):
            yield SimpleNamespace(subtype="error_max_turns")

    monkeypatch.setattr(sdk, 'ClaudeSDKClient', TwoTurnClient)
    monkeypatch.setattr(sdk, 'ResultMessage', SimpleNamespace)

    async def run(complete):
        replies = iter([{'input_tokens': 1000, 'output_tokens': 100},
                        {'input_tokens': 0, 'output_tokens': 0} if complete else {}])

        async def gateway(request):
            if request.path.endswith('/count_tokens'):
                return web.json_response({'input_tokens': 12})
            usage = next(replies)
            if not streaming:
                return web.json_response({'usage': usage} if usage else {})
            # The start's output count is provisional, even if explicitly 0.
            events = [{'type': 'message_start', 'message': {'usage': {
                'input_tokens': usage.get('input_tokens', 0), 'output_tokens': 0,
            }}}, {'type': 'message_delta', 'usage': {'output_tokens': usage['output_tokens']} if usage else {}},
                {'type': 'message_stop'}]
            return web.Response(content_type='text/event-stream', text=''.join(
                f'data: {json.dumps(event)}\n\n' for event in events))

        el = localizer()
        async with server(gateway) as url:
            with pytest.raises(LocalizationFailure) as raised:
                await el._run(GatewayConfig(url, 'unused'))
        assert raised.value.code.value == 'max_turns'
        assert el.cost['requests'] == 2
        assert el.cost['token_usage'] == {'prompt_tokens': 1000, 'completion_tokens': 100}
        return el

    complete, partial = await run(True), await run(False)
    subtotal = Decimal(str(complete.cost['total_cost']))
    assert subtotal > 0
    assert _task_localizer_amount(partial, task_owned=False) == subtotal  # historical subtotal
    assert _task_localizer_amount(partial) is None
    assert _task_localizer_amount(complete) == subtotal
