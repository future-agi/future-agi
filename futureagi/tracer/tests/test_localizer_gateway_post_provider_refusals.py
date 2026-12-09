"""Only a refusal before the provider ran is a known zero.

The AgentCC gateway answers 403 permission_error when an output guardrail
withholds an answer the provider already generated and billed
(handlers_anthropic.go: afterNativeBilling runs before pipelineErr writes the
403). Its body carries no usage, so that spend is not known: the localization
stays UNKNOWN instead of being priced as a smaller known amount. A refusal the
gateway documents as pre-dispatch (400/401/413/429) stays a known zero, and a
4xx that does report usage is priced from what it reports.
"""
from decimal import Decimal

import pytest
from aiohttp import web

from model_hub.tasks.user_evaluation import _task_localizer_amount
from tracer.tests import test_localizer_gateway_refusals as refusals

USAGE = refusals.USAGE
ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "invalid_request_error",
    429: "rate_limit_error",
}


def _gateway_reply(usage=None):
    """The gateway's Anthropic error envelope (anthropicfmt.WriteAPIError),
    optionally reporting the usage the provider consumed."""
    plain = refusals._reply

    def reply(status, streaming):
        if status < 400:
            return plain(status, streaming)
        body = {
            "type": "error",
            "error": {"type": ERROR_TYPES.get(status, "api_error"), "message": "blocked"},
        }
        if usage is not None:
            body["usage"] = usage
        return web.json_response(body, status=status)

    return reply


async def _localize(monkeypatch, statuses, usage=None, streaming=False):
    monkeypatch.setattr(refusals, "_reply", _gateway_reply(usage))
    return await refusals._localize(monkeypatch, statuses, streaming)


async def test_a_403_after_the_provider_ran_is_not_a_known_zero(monkeypatch):
    blocked = await _localize(monkeypatch, [403])

    assert blocked.cost["requests"] == 1
    assert blocked.cost["usage_complete"] is False
    assert _task_localizer_amount(blocked) is None


@pytest.mark.parametrize("streaming", [False, True], ids=["json", "sse"])
async def test_a_withheld_answer_keeps_a_retried_localization_unknown(
    monkeypatch, streaming
):
    blocked = await _localize(monkeypatch, [403, 200], streaming=streaming)

    assert blocked.cost["requests"] == 2
    assert blocked.cost["usage_complete"] is False
    assert _task_localizer_amount(blocked) is None


@pytest.mark.parametrize("status", [404, 409, 422])
async def test_an_undocumented_4xx_without_usage_stays_unknown(monkeypatch, status):
    refused = await _localize(monkeypatch, [status])

    assert refused.cost["usage_complete"] is False
    assert _task_localizer_amount(refused) is None


@pytest.mark.parametrize("refusal", [400, 401, 413, 429])
async def test_a_pre_dispatch_refusal_stays_a_known_zero(monkeypatch, refusal):
    refused = await _localize(monkeypatch, [refusal])

    assert refused.cost["requests"] == 1
    assert refused.cost["usage_complete"] is True
    assert refused.cost["token_usage"] == {"prompt_tokens": 0, "completion_tokens": 0}
    assert _task_localizer_amount(refused) == Decimal("0")


@pytest.mark.parametrize("status", [403, 429])
async def test_a_4xx_reporting_usage_is_priced_from_that_usage(monkeypatch, status):
    reported = await _localize(monkeypatch, [status], usage=USAGE)
    direct = await _localize(monkeypatch, [200])

    assert reported.cost["usage_complete"] is True
    assert reported.cost["token_usage"] == {"prompt_tokens": 1000, "completion_tokens": 100}
    amount = _task_localizer_amount(reported)
    assert amount is not None and amount > 0
    assert amount == _task_localizer_amount(direct)


async def test_a_4xx_reporting_only_input_usage_records_it_but_stays_unknown(
    monkeypatch,
):
    reported = await _localize(monkeypatch, [403], usage={"input_tokens": 1000})

    assert reported.cost["usage_complete"] is False
    assert reported.cost["token_usage"]["prompt_tokens"] == 1000
    assert _task_localizer_amount(reported) is None
