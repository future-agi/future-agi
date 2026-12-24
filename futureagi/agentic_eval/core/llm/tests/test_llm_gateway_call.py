"""The gateway step of ``LLM.call_llm``, and the platform's own model call.

``call_llm`` tries the platform gateway first and falls back to the model
library. ``call_platform_model`` (the chat simulator's first message, the voice
simulator's background choice) must take the same gateway step with a real
``LLM``. The first group pins what ``call_llm`` does at that step, so moving the
step into a method of its own cannot change it; the second group is the
platform's call.
"""

import sys
import types
from unittest.mock import MagicMock, patch

import httpx
import litellm
import openai
import pytest

from agentic_eval.core.llm import llm as llm_module
from agentic_eval.core.llm import platform_model
from agentic_eval.core.llm.completion_result import (
    EmptyCompletionError,
    ProviderRequestRefusalError,
)
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.llm.platform_model import PlatformFeature, call_platform_model

PROMPT = [{"role": "user", "content": "hello"}]


@pytest.fixture
def gateway(monkeypatch):
    """The platform gateway client ``get_gateway_client`` hands out; a test
    sets ``client`` (None means no gateway on this deployment)."""

    holder = types.SimpleNamespace(client=MagicMock())
    module = types.ModuleType("ee.usage.services.gateway_llm_client")
    module.get_gateway_client = lambda: holder.client
    for name in ("ee", "ee.usage", "ee.usage.services"):
        parent = types.ModuleType(name)
        parent.__path__ = []
        monkeypatch.setitem(sys.modules, name, parent)
    monkeypatch.setitem(sys.modules, "ee.usage.services.gateway_llm_client", module)
    return holder


def _response(content="from the gateway", choices=True):
    response = MagicMock()
    response.choices = [MagicMock()] if choices else []
    if choices:
        response.choices[0].message.content = content
    response.usage.total_tokens = 15
    response.usage.prompt_tokens = 10
    response.usage.completion_tokens = 5
    return response


def _gateway_answering(response):
    client = MagicMock()
    client.chat.completions.create.return_value = response
    return client


def _gateway_raising(error):
    client = MagicMock()
    client.chat.completions.create.side_effect = error
    return client


def _gateway_403(code="model_not_permitted", **fields):
    """The SDK's error for a 403 of the gateway."""
    error = {
        "message": "the model is not permitted",
        "type": "permission_error",
        "param": None,
        "code": code,
        **fields,
    }
    response = httpx.Response(
        403, request=httpx.Request("POST", "http://gateway.test/v1/chat/completions")
    )
    return openai.PermissionDeniedError(
        "Error code: 403", response=response, body=error
    )


def _make_llm(*, is_judge=False):
    with patch("agentic_eval.core.llm.llm.LLM._init_client"):
        llm = LLM.__new__(LLM)
        llm.is_judge = is_judge
        llm.provider = "openai"
        llm.model_name = "gpt-4o"
        llm.temperature = 0.7
        llm.max_tokens = 8100
        llm.history = []
        llm.config = {}
        llm.optimizer = False
        llm.api_key = None
        llm.org_id = None
        llm.cost = {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}
        llm.token_usage = {
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
        llm._gateway_client = None
        llm.provider_api_keys = {"openai": "test-key"}
        llm.last_finish_reason = None
        return llm


class TestCallLlmGatewayStep:
    """What ``call_llm`` does at the gateway step, as it did before the step
    was a method of its own."""

    def test_the_gateway_answer_is_returned_and_recorded_once(self, gateway):
        response = _response("gateway text")
        gateway.client = _gateway_answering(response)
        llm = _make_llm()
        with (
            patch.object(llm, "_requires_managed_transport", return_value=False),
            patch.object(llm, "_record_call") as record,
            patch("agentic_eval.core.llm.llm.litellm.completion") as direct,
        ):
            assert llm.call_llm(PROMPT, provider="openai") == "gateway text"
        direct.assert_not_called()
        gateway.client.chat.completions.create.assert_called_once_with(
            model="gpt-4o", messages=PROMPT, temperature=0.7, max_tokens=8100
        )
        record.assert_called_once_with(response)

    def test_a_none_content_is_an_empty_string(self, gateway):
        gateway.client = _gateway_answering(_response(None))
        llm = _make_llm()
        with patch.object(llm, "_requires_managed_transport", return_value=False):
            assert llm.call_llm(PROMPT, provider="openai") == ""

    def test_a_judge_gets_an_empty_completion_error_and_nothing_is_recorded(
        self, gateway
    ):
        gateway.client = _gateway_answering(_response(choices=False))
        llm = _make_llm(is_judge=True)
        with (
            patch.object(llm, "_requires_managed_transport", return_value=False),
            patch.object(llm, "_record_call") as record,
            patch("agentic_eval.core.llm.llm.litellm.completion") as direct,
            pytest.raises(EmptyCompletionError),
        ):
            llm.call_llm(PROMPT, provider="openai")
        direct.assert_not_called()
        record.assert_not_called()

    def test_a_gateway_400_is_a_provider_refusal_and_litellm_is_not_tried(
        self, gateway
    ):
        gateway.client = _gateway_raising(
            litellm.BadRequestError(
                message="Invalid schema", model="gpt-4o", llm_provider="openai"
            )
        )
        llm = _make_llm()
        with (
            patch.object(llm, "_requires_managed_transport", return_value=False),
            patch("agentic_eval.core.llm.llm.litellm.completion") as direct,
            pytest.raises(ProviderRequestRefusalError) as caught,
        ):
            llm.call_llm(PROMPT, provider="openai")
        assert caught.value.status_code == 400
        direct.assert_not_called()

    def test_an_org_rule_is_a_refusal_and_litellm_is_not_tried(self, gateway):
        gateway.client = _gateway_raising(
            _gateway_403(metadata={"reason": "org_provider_denied"})
        )
        llm = _make_llm()
        with (
            patch.object(llm, "_requires_managed_transport", return_value=False),
            patch("agentic_eval.core.llm.llm.litellm.completion") as direct,
            pytest.raises(ProviderRequestRefusalError) as caught,
        ):
            llm.call_llm(PROMPT, provider="openai")
        assert caught.value.status_code == 403
        gateway.client.chat.completions.create.assert_called_once()
        direct.assert_not_called()

    @pytest.mark.parametrize(
        "refusal",
        [
            _gateway_403(metadata={"reason": "key_model_denied"}),
            _gateway_403("permission_denied"),
            _gateway_403("org_mismatch"),
            _gateway_403("key_scope_denied"),
        ],
        ids=["key-model", "key-provider", "org-mismatch", "key-scope"],
    )
    def test_a_refusal_of_the_key_falls_back_to_litellm(self, gateway, refusal):
        gateway.client = _gateway_raising(refusal)
        llm = _make_llm()
        with (
            patch.object(llm, "_requires_managed_transport", return_value=False),
            patch(
                "agentic_eval.core.llm.llm.litellm.completion",
                return_value=_response("from litellm"),
            ) as direct,
        ):
            assert llm.call_llm(PROMPT, provider="openai") == "from litellm"
        direct.assert_called_once()

    def test_another_gateway_failure_falls_back_to_litellm(self, gateway):
        gateway.client = _gateway_raising(RuntimeError("gateway down"))
        llm = _make_llm()
        with (
            patch.object(llm, "_requires_managed_transport", return_value=False),
            patch(
                "agentic_eval.core.llm.llm.litellm.completion",
                return_value=_response("from litellm"),
            ) as direct,
        ):
            assert llm.call_llm(PROMPT, provider="openai") == "from litellm"
        direct.assert_called_once()

    def test_a_managed_model_gateway_failure_is_raised(self, gateway):
        gateway.client = _gateway_raising(RuntimeError("gateway down"))
        llm = _make_llm()
        with (
            patch.object(llm, "_requires_managed_transport", return_value=True),
            patch("agentic_eval.core.llm.llm.litellm.completion") as direct,
            pytest.raises(RuntimeError, match="gateway down"),
        ):
            llm.call_llm(PROMPT, provider="openai")
        direct.assert_not_called()

    def test_a_managed_model_with_no_gateway_is_an_error(self, gateway):
        gateway.client = None
        llm = _make_llm()
        with (
            patch.object(llm, "_requires_managed_transport", return_value=True),
            pytest.raises(RuntimeError, match="Managed gateway client is unavailable"),
        ):
            llm.call_llm(PROMPT, provider="openai")

    def test_no_gateway_goes_to_litellm(self, gateway):
        gateway.client = None
        llm = _make_llm()
        with (
            patch.object(llm, "_requires_managed_transport", return_value=False),
            patch(
                "agentic_eval.core.llm.llm.litellm.completion",
                return_value=_response("from litellm"),
            ),
        ):
            assert llm.call_llm(PROMPT, provider="openai") == "from litellm"

    def test_a_response_format_is_sent_to_the_gateway(self, gateway):
        gateway.client = _gateway_answering(_response("{}"))
        llm = _make_llm()
        with patch.object(llm, "_requires_managed_transport", return_value=False):
            llm.call_llm(
                PROMPT, provider="openai", response_format={"type": "json_object"}
            )
        sent = gateway.client.chat.completions.create.call_args.kwargs
        assert sent["response_format"] == {"type": "json_object"}


class _RecordedLLM:
    """The ``LLM`` objects ``call_platform_model`` builds, kept so a test can
    read what they recorded. They are real ``LLM`` objects."""

    def __init__(self):
        self.made = []

    def __call__(self, **kwargs):
        llm = LLM(**kwargs)
        self.made.append(llm)
        return llm


@pytest.fixture
def platform_llms(monkeypatch):
    """Real ``LLM`` objects for the platform's Vertex models: the constructor
    wants the Vertex environment and builds a Google client, neither of which a
    test has, so both are stood in."""

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/nonexistent/key.json")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setattr(llm_module.genai, "Client", MagicMock())
    recorded = _RecordedLLM()
    monkeypatch.setattr(platform_model, "LLM", recorded)
    return recorded


# The two features that call ``call_platform_model`` today; both run a Vertex
# model.
@pytest.mark.parametrize(
    "feature",
    [
        PlatformFeature.CHAT_SIMULATOR_FIRST_MESSAGE,
        PlatformFeature.VOICE_BACKGROUND_CHOICE,
    ],
)
class TestPlatformModelCall:
    def test_the_gateway_answers_for_the_feature_with_its_own_model(
        self, gateway, platform_llms, feature
    ):
        gateway.client = _gateway_answering(_response("first message"))
        config, temperature = platform_model.PLATFORM_MODELS[feature]
        with patch("litellm.completion") as direct:
            assert call_platform_model(feature, PROMPT) == "first message"
        direct.assert_not_called()
        sent = gateway.client.chat.completions.create.call_args.kwargs
        assert sent["model"] == config.model_name
        assert sent["messages"] == PROMPT
        assert sent["temperature"] == temperature

    def test_the_call_is_recorded_on_the_llm_it_made(
        self, gateway, platform_llms, feature
    ):
        gateway.client = _gateway_answering(_response("first message"))
        with patch("litellm.completion"):
            call_platform_model(feature, PROMPT)
        (llm,) = platform_llms.made
        assert llm.token_usage["prompt_tokens"] == 10
        assert llm.token_usage["completion_tokens"] == 5

    def test_no_gateway_goes_to_the_model_library(
        self, gateway, platform_llms, feature
    ):
        gateway.client = None
        with patch(
            "litellm.completion", return_value=_response("from litellm")
        ) as direct:
            assert call_platform_model(feature, PROMPT) == "from litellm"
        direct.assert_called_once()

    def test_a_failed_gateway_call_goes_to_the_model_library(
        self, gateway, platform_llms, feature
    ):
        gateway.client = _gateway_raising(RuntimeError("gateway down"))
        with patch(
            "litellm.completion", return_value=_response("from litellm")
        ) as direct:
            assert call_platform_model(feature, PROMPT) == "from litellm"
        direct.assert_called_once()

    def test_an_org_rule_is_a_refusal_and_the_model_library_is_not_tried(
        self, gateway, platform_llms, feature
    ):
        gateway.client = _gateway_raising(
            _gateway_403(metadata={"reason": "org_provider_denied"})
        )
        with (
            patch("litellm.completion") as direct,
            pytest.raises(ProviderRequestRefusalError),
        ):
            call_platform_model(feature, PROMPT)
        gateway.client.chat.completions.create.assert_called_once()
        direct.assert_not_called()
