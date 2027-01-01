"""Where Insights' model calls go, without a database.

Turing runs on Future AGI keys: Cloud reaches it through its own gateway, a
licensed self-hosted install through the license's managed service (its local
gateway has no Turing models). A deployment's own models go through its
gateway, and an OSS install never gets as far as a model call.
"""

import json
import re
import threading
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from rest_framework import status

from ee.agenthub.insights import llm
from ee.licensing.activation_client import ManagedServiceError

REPLY = '{"ok": true}'
USAGE = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}


class Gateway:
    """The gateway's OpenAI client: records each request and answers with
    the gateway's cost header."""

    def __init__(self, cost="0.004"):
        self.requests = []
        # Replies to give, in order, before the usual one.
        self.replies = []

        def create(**kwargs):
            self.requests.append(kwargs)
            content = self.replies.pop(0) if self.replies else REPLY
            response = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
                usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=200),
            )
            return SimpleNamespace(
                headers={"x-agentcc-cost": cost}, parse=lambda: response
            )

        self.chat = SimpleNamespace(
            completions=SimpleNamespace(
                with_raw_response=SimpleNamespace(create=create)
            )
        )


@pytest.fixture
def deployment(monkeypatch, settings):
    """Insights on its default models, on Cloud or self-hosted, with the
    gateway and the managed service both recorded."""
    gateway = Gateway()
    managed = []

    def chat_completion(payload, *, timeout=None):
        managed.append((payload, timeout))
        return {"choices": [{"message": {"content": REPLY}}], "usage": dict(USAGE)}

    monkeypatch.setattr(
        "ee.usage.services.gateway_llm_client.get_gateway_client", lambda: gateway
    )
    monkeypatch.setattr("ee.licensing.managed_ai.chat_completion", chat_completion)
    monkeypatch.setattr(llm.time, "sleep", lambda *_: None)
    monkeypatch.setattr(llm, "_NO_TEMPERATURE", set())
    for name in ("INSIGHTS_FAST_MODEL", "INSIGHTS_THINKING_MODEL"):
        setattr(settings, name, None)
        monkeypatch.delenv(name, raising=False)

    def on(*, cloud):
        monkeypatch.setattr(
            "ee.usage.deployment.DeploymentMode.is_cloud", staticmethod(lambda: cloud)
        )
        return gateway, managed

    return on


def test_cloud_calls_turing_on_its_gateway(deployment):
    gateway, managed = deployment(cloud=True)
    spend = llm.Spend()

    assert llm.chat_json("s", "u", tier=llm.FAST, spend=spend) == {"ok": True}
    assert managed == []
    [request] = gateway.requests
    assert request["model"] == "turing_flash"
    assert request["timeout"] == 180
    # The gateway's own figure, from its cost header.
    assert spend.cost_usd == pytest.approx(0.004)


def test_self_hosted_calls_turing_through_the_managed_service(deployment):
    gateway, managed = deployment(cloud=False)
    spend = llm.Spend()

    answer = llm.chat_json(
        "sys", "user", tier=llm.THINKING, max_tokens=900, temperature=0.1, spend=spend
    )

    assert answer == {"ok": True}
    assert gateway.requests == []
    [(payload, timeout)] = managed
    assert payload == {
        "model": "turing_large",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "user"},
        ],
        "temperature": 0.1,
        "max_tokens": 900,
    }
    assert timeout == 180
    # No cost header comes back: the tokens at Turing's price.
    assert (spend.calls, spend.prompt_tokens, spend.completion_tokens) == (1, 1000, 200)
    assert spend.cost_usd == pytest.approx(
        llm.call_cost("turing_large", 0.0, 1000, 200)
    )
    assert spend.cost_usd > 0


def test_a_call_priced_by_its_tokens_keeps_the_held_price(settings, monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(
        model_pricing, "_utcnow", lambda: datetime(2027, 1, 2, tzinfo=UTC)
    )
    settings.PLATFORM_AI_PRICES_AT = None
    current = llm.call_cost("gemini-3.7-flash", 0.0, 1_000_000, 0)
    settings.PLATFORM_AI_PRICES_AT = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)

    assert 0 < llm.call_cost("gemini-3.7-flash", 0.0, 1_000_000, 0) < current


def test_self_hosted_calls_its_own_models_on_its_gateway(deployment, settings):
    gateway, managed = deployment(cloud=False)
    settings.INSIGHTS_FAST_MODEL = "gpt-4o-mini"

    assert llm.chat_json("s", "u", tier=llm.FAST) == {"ok": True}
    assert managed == []
    assert [request["model"] for request in gateway.requests] == ["gpt-4o-mini"]


def test_a_rejected_service_token_is_retried(deployment, monkeypatch):
    deployment(cloud=False)
    attempts = []

    def once_rejected(payload, *, timeout=None):
        attempts.append(payload["model"])
        if len(attempts) == 1:
            raise ManagedServiceError("TOKEN_EXPIRED", "Service token rejected")
        return {"choices": [{"message": {"content": REPLY}}], "usage": dict(USAGE)}

    monkeypatch.setattr("ee.licensing.managed_ai.chat_completion", once_rejected)
    spend = llm.Spend()

    assert llm.chat_json("s", "u", tier=llm.FAST, spend=spend) == {"ok": True}
    assert attempts == ["turing_flash", "turing_flash"]
    assert spend.calls == 1


def test_managed_service_failures_reach_users_as_model_unavailable(
    deployment, monkeypatch
):
    deployment(cloud=False)

    def refuse(payload, *, timeout=None):
        raise ManagedServiceError("SERVICE_ERROR", "Managed AI service error (502)")

    monkeypatch.setattr("ee.licensing.managed_ai.chat_completion", refuse)

    with pytest.raises(llm.InsightModelError) as caught:
        llm.chat_json("s", "u", tier=llm.FAST)
    assert caught.value.unavailable
    assert "SERVICE_ERROR" not in str(caught.value)


def test_an_error_body_is_a_provider_failure_not_a_cut_off_reply(
    deployment, monkeypatch
):
    deployment(cloud=False)
    budgets = []

    def error_body(payload, *, timeout=None):
        budgets.append(payload["max_tokens"])
        return {"error": {"message": "max_tokens is too large"}}

    monkeypatch.setattr("ee.licensing.managed_ai.chat_completion", error_body)

    with pytest.raises(llm.InsightModelError) as caught:
        llm.chat_json("s", "u", tier=llm.FAST, max_tokens=700)
    assert caught.value.unavailable
    # A cut-off reply is retried with a larger budget; an error isn't.
    assert budgets == [700, 700, 700]


def test_oss_refuses_insights_before_any_model_call(deployment, monkeypatch):
    from rest_framework.test import APIRequestFactory, force_authenticate

    from tfc.capabilities import service
    from tfc.licensing.types import DeploymentFlavor, DeploymentLocation
    from tracer import urls as tracer_urls

    gateway, managed = deployment(cloud=False)
    for name in (
        "_license_resolver",
        "_cloud_plan_resolver",
        "_deployment_flavor",
        "_deployment_location",
        "_configured",
    ):
        monkeypatch.setattr(service, name, getattr(service, name))
    service.configure(
        flavor=DeploymentFlavor.OSS, location=DeploymentLocation.SELF_HOSTED
    )

    user = SimpleNamespace(
        is_authenticated=True, organization=SimpleNamespace(id=uuid.uuid4())
    )
    factory = APIRequestFactory()
    answered = 0
    for pattern in tracer_urls.urlpatterns:
        route = str(pattern.pattern)
        if not route.startswith("insights/"):
            continue
        view = pattern.callback.view_class
        kwargs = {name: uuid.uuid4() for name in re.findall(r"<uuid:(\w+)>", route)}
        for method in ("get", "post", "put", "patch", "delete"):
            if not hasattr(view, method):
                continue
            request = getattr(factory, method)(f"/tracer/{route}")
            force_authenticate(request, user=user)
            response = view.as_view()(request, **kwargs)
            assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
            assert response.data["error"]["detail"]["feature"] == "insights"
            answered += 1

    assert answered
    assert managed == [] and gateway.requests == []


def _bad_request(message, code=400):
    """The gateway's answer when the provider refuses a parameter (or, with
    another code, the call), as the OpenAI client raises it."""
    import httpx
    import openai

    request = httpx.Request("POST", "http://gateway.test/v1/chat/completions")
    body = {"error": {"message": message, "type": "invalid_request_error"}}
    response = httpx.Response(code, request=request, json=body)
    return openai.APIStatusError(message, response=response, body=body)


class RefusesTemperature(Gateway):
    """A gateway whose model refuses any request that sets temperature."""

    def __init__(self, message="temperature is not supported for this model", code=400):
        super().__init__()
        answer = self.chat.completions.with_raw_response.create

        def create(**kwargs):
            if "temperature" in kwargs:
                self.requests.append(kwargs)
                raise _bad_request(message, code)
            return answer(**kwargs)

        self.chat.completions.with_raw_response.create = create


@pytest.fixture
def own_model(deployment, monkeypatch, settings):
    """A self-hosted install whose thinking tier is its own model on its
    gateway, which refuses temperature."""
    deployment(cloud=False)
    settings.INSIGHTS_THINKING_MODEL = f"claude-thinking-{uuid.uuid4().hex[:8]}"

    def use(gateway):
        monkeypatch.setattr(
            "ee.usage.services.gateway_llm_client.get_gateway_client",
            lambda: gateway,
        )
        return settings.INSIGHTS_THINKING_MODEL

    return use


def test_a_model_that_refuses_temperature_is_asked_again_without_it(own_model):
    gateway = RefusesTemperature()
    model = own_model(gateway)
    spend = llm.Spend()

    answer = llm.chat_json("s", "u", tier=llm.THINKING, temperature=0.3, spend=spend)

    assert answer == {"ok": True}
    refused, answered = gateway.requests
    assert refused["model"] == answered["model"] == model
    assert refused["temperature"] == 0.3
    assert "temperature" not in answered
    # The refused call wasn't answered: only the answer is counted.
    assert spend.calls == 1


def test_later_calls_to_that_model_leave_temperature_out(own_model):
    gateway = RefusesTemperature()
    own_model(gateway)
    llm.chat_json("s", "u", tier=llm.THINKING)
    gateway.requests.clear()

    assert llm.chat_json("s", "u", tier=llm.THINKING) == {"ok": True}
    [request] = gateway.requests
    assert "temperature" not in request


def test_a_refusal_that_is_not_about_temperature_still_fails_at_once(own_model):
    gateway = RefusesTemperature(message="max_tokens is too large for this model")
    own_model(gateway)

    with pytest.raises(llm.InsightModelError) as caught:
        llm.chat_json("s", "u", tier=llm.THINKING)
    assert str(caught.value) == llm.MODEL_REFUSED_MESSAGE
    # No second request, with or without temperature.
    assert len(gateway.requests) == 1
    assert "temperature" in gateway.requests[0]


def test_a_model_that_accepts_temperature_keeps_it(deployment, settings):
    gateway, _ = deployment(cloud=False)
    settings.INSIGHTS_FAST_MODEL = "gpt-4o-mini"

    llm.chat_json("s", "u", tier=llm.FAST, temperature=0.1)
    llm.chat_json("s", "u", tier=llm.FAST, temperature=0.1)

    assert [r["temperature"] for r in gateway.requests] == [0.1, 0.1]


def test_a_refusal_without_temperature_too_fails_as_before(own_model):
    gateway = RefusesTemperature()
    own_model(gateway)

    def refuse_all(**kwargs):
        gateway.requests.append(kwargs)
        raise _bad_request("temperature is not supported for this model")

    gateway.chat.completions.with_raw_response.create = refuse_all

    with pytest.raises(llm.InsightModelError) as caught:
        llm.chat_json("s", "u", tier=llm.THINKING)
    assert str(caught.value) == llm.MODEL_REFUSED_MESSAGE
    # The call with temperature, the one without it, and nothing more.
    assert ["temperature" in r for r in gateway.requests] == [True, False]


def test_the_first_refusal_is_logged_with_the_model(own_model, monkeypatch):
    model = own_model(RefusesTemperature())
    warnings = []
    monkeypatch.setattr(
        llm.logger, "warning", lambda event, **kw: warnings.append((event, kw))
    )

    llm.chat_json("s", "u", tier=llm.THINKING)
    llm.chat_json("s", "u", tier=llm.THINKING)

    [fields] = [
        kw for event, kw in warnings if event == "insight_model_refused_temperature"
    ]
    assert fields["model"] == model
    assert "temperature is not supported" in fields["error"]


def test_without_a_gateway_client_temperature_is_still_sent(own_model, monkeypatch):
    model = own_model(None)
    calls = []

    def call_llm(**kwargs):
        calls.append(kwargs)
        return '{"ok": true}'

    monkeypatch.setattr("ee.usage.services.gateway_llm_client.call_llm", call_llm)

    answer = llm.chat_json("s", "u", tier=llm.THINKING, temperature=0.3)

    assert answer == {"ok": True}
    [request] = calls
    assert request["model"] == model
    assert request["temperature"] == 0.3


def test_a_model_is_not_remembered_when_the_call_without_temperature_fails_too(
    own_model, monkeypatch
):
    """An error can mention temperature without being about it: only a call
    that works without it shows that it was the problem."""
    gateway = RefusesTemperature()
    own_model(gateway)

    def refuse_all(**kwargs):
        gateway.requests.append(kwargs)
        raise _bad_request("bad request: temperature=0.2, max_tokens=999999")

    gateway.chat.completions.with_raw_response.create = refuse_all
    warnings = []
    monkeypatch.setattr(
        llm.logger, "warning", lambda event, **kw: warnings.append(event)
    )

    for _ in range(2):
        with pytest.raises(llm.InsightModelError):
            llm.chat_json("s", "u", tier=llm.THINKING)

    sent = ["temperature" in r for r in gateway.requests]
    assert sent == [True, False, True, False]
    assert "insight_model_refused_temperature" not in warnings


def test_a_passing_failure_on_the_call_without_temperature_is_retried(
    own_model, monkeypatch
):
    gateway = RefusesTemperature()
    own_model(gateway)
    answer = gateway.chat.completions.with_raw_response.create
    failures = [RuntimeError("upstream timed out")]

    def create(**kwargs):
        if "temperature" not in kwargs and failures:
            gateway.requests.append(kwargs)
            raise failures.pop()
        return answer(**kwargs)

    gateway.chat.completions.with_raw_response.create = create
    monkeypatch.setattr(llm.time, "sleep", lambda seconds: None)

    assert llm.chat_json("s", "u", tier=llm.THINKING) == {"ok": True}
    # Nothing was learned from the failed call, so the next attempt starts over.
    sent = ["temperature" in r for r in gateway.requests]
    assert sent == [True, False, True, False]
    gateway.requests.clear()
    llm.chat_json("s", "u", tier=llm.THINKING)
    [request] = gateway.requests
    assert "temperature" not in request


def test_a_422_refusal_of_temperature_is_asked_again_without_it(own_model):
    gateway = RefusesTemperature(code=422)
    model = own_model(gateway)

    assert llm.chat_json("s", "u", tier=llm.THINKING, temperature=0.3) == {"ok": True}
    assert ["temperature" in r for r in gateway.requests] == [True, False]
    assert model in llm._NO_TEMPERATURE


@pytest.mark.parametrize("code", [401, 403, 404])
def test_a_refusal_that_is_not_about_a_parameter_is_not_asked_again(own_model, code):
    """A guardrail block (403) or a missing model (404) can mention temperature
    in its words, and the call it follows may already have been paid for."""
    gateway = RefusesTemperature(
        message="Request blocked by guardrail: temperature policy", code=code
    )
    model = own_model(gateway)

    with pytest.raises(llm.InsightModelError):
        llm.chat_json("s", "u", tier=llm.THINKING)
    assert len(gateway.requests) == 1
    assert model not in llm._NO_TEMPERATURE


def test_a_temperature_of_zero_is_sent_and_then_left_out(own_model):
    gateway = RefusesTemperature()
    own_model(gateway)

    llm.chat_json("s", "u", tier=llm.THINKING, temperature=0.0)

    refused, answered = gateway.requests
    assert refused["temperature"] == 0.0
    assert "temperature" not in answered


def test_a_cut_off_reply_to_the_call_without_temperature_is_retried_without_it(
    own_model,
):
    gateway = RefusesTemperature()
    model = own_model(gateway)
    gateway.replies = ['{"ok": tr']

    assert llm.chat_json("s", "u", tier=llm.THINKING) == {"ok": True}
    # The refused call, the call without temperature (cut off), and its retry.
    assert ["temperature" in r for r in gateway.requests] == [True, False, False]
    # The first call without it worked, so the model is remembered.
    assert model in llm._NO_TEMPERATURE


def test_two_calls_that_learn_it_together_warn_once(own_model, monkeypatch):
    gateway = RefusesTemperature()
    model = own_model(gateway)
    warnings = []

    def warn(event, **fields):
        warnings.append(event)
        # Stay inside the warning long enough for the other thread to reach it.
        threading.Event().wait(0.3)

    monkeypatch.setattr(llm.logger, "warning", warn)
    start = threading.Barrier(2)

    def call():
        start.wait()
        llm.chat_json("s", "u", tier=llm.THINKING)

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert warnings.count("insight_model_refused_temperature") == 1
    assert model in llm._NO_TEMPERATURE


@pytest.mark.parametrize(
    ("reply", "read"),
    [
        ('{"a": {"b": 1}}', {"a": {"b": 1}}),
        # A whole answer with a bracket too many, as small models write it.
        ('{"a": {"b": 1}}}', {"a": {"b": 1}}),
        ('```json\n{"a": 1}\n}\n```', {"a": 1}),
        ('Here is the answer:\n```json\n{"a": 1}\n```\nThanks.', {"a": 1}),
        ('Here it is: {"a": 1}', {"a": 1}),
        ("[1, 2]]", [1, 2]),
        # Stray closers on lines of their own.
        ('{"a":{"b":1}}}\n}', {"a": {"b": 1}}),
        ('```json\n{"a": 1}\n}\n]\n```\nThanks.', {"a": 1}),
        # Prose around the fence, with a bracket of its own before it.
        ('For {name}, see:\n```json\n{"a": 1}\n```\nUse {it} well.', {"a": 1}),
        ("Here: ```[1, 2]``` as asked.", [1, 2]),
    ],
)
def test_a_reply_is_read_past_stray_closing_brackets(reply, read):
    assert llm.parse_json(reply) == read


@pytest.mark.parametrize("indent", [None, 2])
@pytest.mark.parametrize(
    "quote", ['```json\n{"x":1}\n```', "```\n[1]\n```", "see ```[1]``` here"]
)
@pytest.mark.parametrize(
    "around",
    ["{}", "Here it is: {}", "Here it is:\n{}", "Here:\n```json\n{}\n```\nThanks."],
)
def test_a_code_fence_quoted_in_the_answer_is_part_of_it(around, quote, indent):
    answer = {"evidence": [{"quote": quote}]}
    reply = around.replace("{}", json.dumps(answer, indent=indent))
    assert llm.parse_json(reply) == answer


@pytest.mark.parametrize(
    "reply",
    [
        # Closed early: the first object is only part of the answer.
        '{"lenses": {"want": 1}}, "outcome": "resolved"}',
        '{"a": 1} {"a": 2}',
        '{"a": {"b": 1}',
        '{"a": "cut o',
        "no answer",
    ],
)
def test_a_reply_that_is_partial_or_double_is_refused(reply):
    with pytest.raises(ValueError):
        llm.parse_json(reply)


@pytest.mark.parametrize(
    "reply",
    [
        '{"a": 1}\nAnything else?',
        '{"a": 1}}\n} and more',
        'Here it is: {"a": 1}\nAnything else?',
        '```json\n{"a": 1}, "b": 2}\n```',
    ],
)
def test_a_reply_with_trailing_non_json_garbage_is_refused(reply):
    with pytest.raises(ValueError, match="trailing"):
        llm.parse_json(reply)
