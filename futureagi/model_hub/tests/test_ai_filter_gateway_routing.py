"""The AI filter on a deployment that reaches its model through the gateway.

The filter runs a Vertex model. With a gateway client the deployment needs no
Vertex credentials of its own; a direct Vertex request without them is refused
with the name of the missing variable. The ``LLM`` here is the real one: only
the gateway client, the Google client and the model library are stood in.
"""

import json
from types import SimpleNamespace
from unittest import mock

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core.llm import platform_model
from agentic_eval.core.llm.llm import LLM, VertexCredentialsMissingError
from agentic_eval.core.utils.model_config import ModelConfigs
from model_hub.views import ai_filter

# The deployment's gateway client is part of the enterprise package.
pytestmark = pytest.mark.requires_ee

MODEL = ModelConfigs.VERTEX_GEMINI_3_5_FLASH_LITE
PROMPT = [{"role": "user", "content": "show failed calls"}]
SCHEMA = [
    {
        "field": "status",
        "label": "Status",
        "type": "enum",
        "category": "system",
        "operators": ["is", "is_not"],
        "choices": ["failed", "completed"],
    }
]
FAILED_CALLS = [{"field": "status", "operator": "is", "value": "failed"}]


def _response(content="", tool_calls=None):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=tool_calls),
                finish_reason="stop",
            )
        ],
        usage=None,
    )


def _submit_filter(filters):
    return SimpleNamespace(
        id="submit-1",
        function=SimpleNamespace(
            name="submit_filter", arguments=json.dumps({"filters": filters})
        ),
    )


def _build_llm():
    return LLM(provider=MODEL.provider, model_name=MODEL.model_name)


def _post(mode):
    request = APIRequestFactory().post(
        "/model-hub/ai-filter/",
        {"mode": mode, "query": "show failed calls", "schema": SCHEMA},
        format="json",
    )
    request.workspace = mock.Mock()
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
    return ai_filter.AIFilterView.as_view()(request)


@pytest.fixture(autouse=True)
def direct(monkeypatch):
    """No Vertex credentials, and the ways to reach Vertex directly."""
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    calls = SimpleNamespace(
        google=mock.MagicMock(),
        completion=mock.MagicMock(),
        acompletion=mock.AsyncMock(),
    )
    monkeypatch.setattr(llm_module.genai, "Client", calls.google)
    monkeypatch.setattr(llm_module.litellm, "completion", calls.completion)
    monkeypatch.setattr(llm_module.litellm, "acompletion", calls.acompletion)
    monkeypatch.setattr(LLM, "GATEWAY_RETRY_BACKOFF", (0, 0, 0))
    monkeypatch.setattr(LLM, "_record_call", mock.Mock())
    return calls


def _set_gateway(monkeypatch, client, async_client):
    module = "ee.usage.services.gateway_llm_client"
    monkeypatch.setattr(f"{module}.get_gateway_client", lambda: client)
    monkeypatch.setattr(f"{module}.get_async_gateway_client", lambda: async_client)


@pytest.fixture
def gateway(monkeypatch):
    """The ``create`` of the deployment's gateway clients, sync and async."""
    client = mock.MagicMock()
    # A bounded call sends through a copy of the client with its own timeout.
    client.with_options.return_value = client
    async_client = mock.MagicMock()
    async_client.chat.completions.create = mock.AsyncMock()
    _set_gateway(monkeypatch, client, async_client)
    return SimpleNamespace(
        create=client.chat.completions.create,
        acreate=async_client.chat.completions.create,
    )


@pytest.fixture
def no_gateway(monkeypatch):
    _set_gateway(monkeypatch, None, None)


def _assert_nothing_sent_directly(direct):
    direct.google.assert_not_called()
    direct.completion.assert_not_called()
    direct.acompletion.assert_not_called()


def test_smart_filter_is_answered_by_the_gateway(gateway, direct):
    gateway.create.return_value = _response(tool_calls=[_submit_filter(FAILED_CALLS)])

    filters = ai_filter._run_smart_agent("show failed calls", SCHEMA, mock.Mock())

    assert filters == FAILED_CALLS
    gateway.create.assert_called_once()
    assert gateway.create.call_args.kwargs["model"] == MODEL.model_name
    _assert_nothing_sent_directly(direct)


@pytest.mark.parametrize(
    ("mode", "content", "expected"),
    [
        ("build_filters", json.dumps(FAILED_CALLS), {"filters": FAILED_CALLS}),
        ("select_fields", '{"fields": ["status"]}', {"fields": ["status"]}),
    ],
)
def test_other_modes_are_answered_by_the_gateway(
    gateway, direct, mode, content, expected
):
    gateway.create.return_value = _response(content)

    response = _post(mode)

    assert response.status_code == 200
    assert response.data["result"] == expected
    gateway.create.assert_called_once()
    _assert_nothing_sent_directly(direct)


def test_no_gateway_and_no_credentials_is_unavailable(no_gateway, direct):
    response = _post("build_filters")

    assert response.status_code == 503
    assert response.data["code"] == "ai_filter_unavailable"
    _assert_nothing_sent_directly(direct)


@pytest.mark.parametrize(
    ("present", "missing"),
    [
        ({}, "GOOGLE_APPLICATION_CREDENTIALS"),
        (
            {"GOOGLE_APPLICATION_CREDENTIALS": "/nonexistent/key.json"},
            "GOOGLE_CLOUD_PROJECT",
        ),
        (
            {"GOOGLE_CLOUD_PROJECT": "test-project"},
            "GOOGLE_APPLICATION_CREDENTIALS",
        ),
    ],
)
def test_no_gateway_names_the_missing_variable(
    no_gateway, direct, monkeypatch, present, missing
):
    for name, value in present.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(
        ValueError, match=f"^{missing} environment variable must be set$"
    ):
        _build_llm()

    _assert_nothing_sent_directly(direct)


def test_credentials_build_the_direct_clients(no_gateway, direct, monkeypatch):
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/nonexistent/key.json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")

    llm = _build_llm()

    assert direct.google.call_count == 2
    assert llm.llm_client is direct.google.return_value
    assert llm.llm_client_async is direct.google.return_value


def test_credentials_keep_the_direct_call_after_a_gateway_failure(
    gateway, direct, monkeypatch
):
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/nonexistent/key.json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    gateway.create.side_effect = RuntimeError("gateway down")
    direct.completion.return_value = _response("direct answer")

    response = _build_llm()._get_completion_with_tools(PROMPT, [])

    assert response.choices[0].message.content == "direct answer"
    direct.completion.assert_called_once()


# After a failed gateway call the next step is a direct Vertex request. The
# gateway's own attempts are not repeated and no fallback model is tried.
@pytest.mark.parametrize(
    "call",
    [
        lambda llm: llm._get_completion_with_tools(PROMPT, []),
        lambda llm: llm._get_completion_content(PROMPT),
    ],
    ids=["tools", "content"],
)
def test_a_gateway_failure_is_not_sent_to_vertex_directly(gateway, direct, call):
    gateway.create.side_effect = RuntimeError("gateway down")
    llm = _build_llm()

    with pytest.raises(
        VertexCredentialsMissingError, match="GOOGLE_APPLICATION_CREDENTIALS"
    ):
        call(llm)

    assert gateway.create.call_count == LLM.GATEWAY_MAX_ATTEMPTS
    _assert_nothing_sent_directly(direct)


async def test_an_async_gateway_failure_is_not_sent_to_vertex_directly(gateway, direct):
    gateway.acreate.side_effect = RuntimeError("gateway down")
    llm = _build_llm()

    with pytest.raises(
        VertexCredentialsMissingError, match="GOOGLE_APPLICATION_CREDENTIALS"
    ):
        await llm._get_completion_content_async(PROMPT)

    assert gateway.acreate.await_count == LLM.GATEWAY_MAX_ATTEMPTS
    _assert_nothing_sent_directly(direct)


def test_a_failed_single_gateway_call_is_not_sent_to_vertex_directly(gateway, direct):
    gateway.create.side_effect = RuntimeError("gateway down")
    llm = _build_llm()

    with pytest.raises(
        VertexCredentialsMissingError, match="GOOGLE_APPLICATION_CREDENTIALS"
    ):
        llm.call_llm(PROMPT, provider=MODEL.provider)

    gateway.create.assert_called_once()
    _assert_nothing_sent_directly(direct)


def test_a_failed_platform_model_call_is_not_sent_to_vertex_directly(gateway, direct):
    gateway.create.side_effect = RuntimeError("gateway down")

    with pytest.raises(
        VertexCredentialsMissingError, match="GOOGLE_APPLICATION_CREDENTIALS"
    ):
        platform_model.call_platform_model(
            platform_model.PlatformFeature.CHAT_SIMULATOR_FIRST_MESSAGE, PROMPT
        )

    gateway.create.assert_called_once()
    _assert_nothing_sent_directly(direct)
