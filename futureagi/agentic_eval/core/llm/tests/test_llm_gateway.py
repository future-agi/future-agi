"""Tests for LLM gateway-first routing."""

import sys
import time
import types
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest


class TestLLMOrgId:
    def test_org_id_defaults_to_none(self):
        with patch("agentic_eval.core.llm.llm.LLM._init_client"):
            from agentic_eval.core.llm.llm import LLM

            llm = LLM.__new__(LLM)
            LLM.__init__(llm, provider="openai", model_name="gpt-4o")
            assert llm.org_id is None

    def test_org_id_stored_on_instance(self):
        with patch("agentic_eval.core.llm.llm.LLM._init_client"):
            from agentic_eval.core.llm.llm import LLM

            llm = LLM.__new__(LLM)
            LLM.__init__(llm, provider="openai", model_name="gpt-4o", org_id="org-123")
            assert llm.org_id == "org-123"


class TestLLMGatewayFirstRouting:
    @pytest.fixture(autouse=True)
    def licensed(self, settings):
        # A retained gateway client exists only with a license key or the
        # cloud internal key. The test settings set a key; state it here so
        # these routing tests do not depend on that. Keyless retained clients
        # are denied before any send: see
        # ee/licensing/tests/test_retained_gateway_egress.py.
        settings.EE_LICENSE_KEY = "fixture-license"

    def _make_llm(self, org_id=None, gateway_client=None):
        with patch("agentic_eval.core.llm.llm.LLM._init_client"):
            from agentic_eval.core.llm.llm import LLM

            llm = LLM.__new__(LLM)
            llm.provider = "openai"
            llm.model_name = "gpt-4o"
            llm.temperature = 0.7
            llm.max_tokens = 8100
            llm.history = []
            llm.config = {}
            llm.optimizer = False
            llm.api_key = None
            llm.org_id = org_id
            llm.cost = {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}
            llm.token_usage = {
                "total_tokens": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
            }
            llm._gateway_client = gateway_client
            llm.provider_api_keys = {"openai": "test-key"}
            return llm

    def _mock_gateway_response(self, content="gateway response"):
        mock_gateway = MagicMock()
        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = content
        mock_response.usage.total_tokens = 10
        mock_response.usage.prompt_tokens = 5
        mock_response.usage.completion_tokens = 5
        mock_gateway.chat.completions.create.return_value = mock_response
        return mock_gateway

    @patch("agentic_eval.core.llm.llm.log_to_clickhouse")
    def test_gateway_success_skips_litellm(self, mock_ch):
        mock_gateway = self._mock_gateway_response("gateway response")
        llm = self._make_llm(org_id="org-123", gateway_client=mock_gateway)

        with patch("agentic_eval.core.llm.llm.litellm") as mock_litellm:
            result = llm._get_completion_content(
                messages=[{"role": "user", "content": "hello"}]
            )
            assert result == "gateway response"
            mock_litellm.completion.assert_not_called()

    @patch("agentic_eval.core.llm.llm.log_to_clickhouse")
    def test_gateway_failure_falls_back_to_litellm(self, mock_ch):
        mock_gateway = MagicMock()
        mock_gateway.chat.completions.create.side_effect = Exception("gateway down")

        mock_litellm_response = MagicMock()
        mock_litellm_response.choices = [MagicMock()]
        mock_litellm_response.choices[0].message.content = "litellm response"
        mock_litellm_response.usage.total_tokens = 10
        mock_litellm_response.usage.prompt_tokens = 5
        mock_litellm_response.usage.completion_tokens = 5

        llm = self._make_llm(org_id=None, gateway_client=mock_gateway)

        with patch("agentic_eval.core.llm.llm.litellm") as mock_litellm:
            mock_litellm.completion.return_value = mock_litellm_response
            result = llm._get_completion_content(
                messages=[{"role": "user", "content": "hello"}]
            )
            assert result == "litellm response"

    @patch("agentic_eval.core.llm.llm.log_to_clickhouse")
    def test_gateway_sends_org_id_header(self, mock_ch):
        mock_gateway = self._mock_gateway_response("ok")
        llm = self._make_llm(org_id="org-456", gateway_client=mock_gateway)

        llm._get_completion_content(messages=[{"role": "user", "content": "hello"}])

        call_kwargs = mock_gateway.chat.completions.create.call_args
        assert call_kwargs.kwargs.get("extra_headers", {}).get("X-Org-Id") == "org-456"

    @patch("agentic_eval.core.llm.llm.log_to_clickhouse")
    def test_gateway_forwards_response_format(self, mock_ch):
        mock_gateway = self._mock_gateway_response("ok")
        llm = self._make_llm(org_id=None, gateway_client=mock_gateway)

        llm._get_completion_content(
            messages=[{"role": "user", "content": "hello"}],
            response_format={"type": "json_object"},
        )

        call_kwargs = mock_gateway.chat.completions.create.call_args
        assert call_kwargs.kwargs.get("response_format") == {"type": "json_object"}

    @patch("agentic_eval.core.llm.llm.log_to_clickhouse")
    def test_gateway_forwards_safe_openai_metadata(self, mock_ch):
        mock_gateway = self._mock_gateway_response("ok")
        llm = self._make_llm(org_id="org-789", gateway_client=mock_gateway)

        payload = {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "hello"}],
            "temperature": 0.1,
            "max_tokens": 42,
            "response_format": {"type": "json_object"},
            "stream": True,
            "stream_options": {"include_usage": True},
            "unknown_internal_field": "skip-me",
        }

        llm._try_gateway_completion(payload)

        call_kwargs = mock_gateway.chat.completions.create.call_args
        assert call_kwargs.kwargs.get("response_format") == {"type": "json_object"}
        assert call_kwargs.kwargs.get("stream") is True
        assert call_kwargs.kwargs.get("stream_options") == {"include_usage": True}
        assert "unknown_internal_field" not in call_kwargs.kwargs

    @patch("agentic_eval.core.llm.llm.log_to_clickhouse")
    def test_no_gateway_when_client_is_none(self, mock_ch):
        mock_litellm_response = MagicMock()
        mock_litellm_response.choices = [MagicMock()]
        mock_litellm_response.choices[0].message.content = "litellm only"
        mock_litellm_response.usage.total_tokens = 10
        mock_litellm_response.usage.prompt_tokens = 5
        mock_litellm_response.usage.completion_tokens = 5

        llm = self._make_llm(org_id=None, gateway_client=None)

        with patch("agentic_eval.core.llm.llm.litellm") as mock_litellm:
            mock_litellm.completion.return_value = mock_litellm_response
            result = llm._get_completion_content(
                messages=[{"role": "user", "content": "hello"}]
            )
            assert result == "litellm only"

    @patch("agentic_eval.core.llm.llm.log_to_clickhouse")
    def test_futureagi_managed_model_uses_managed_ai_service(
        self, mock_ch, monkeypatch
    ):
        managed = types.ModuleType("ee.licensing.managed_ai")

        def is_managed_model(model):
            return str(model).startswith("turing_")

        calls = []

        def chat_completion(payload):
            calls.append(payload)
            return {
                "choices": [{"message": {"content": "managed ai response"}}],
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 3,
                    "total_tokens": 5,
                },
            }

        managed.is_managed_model = is_managed_model
        managed.chat_completion = chat_completion

        ee_module = types.ModuleType("ee")
        licensing_module = types.ModuleType("ee.licensing")
        monkeypatch.setitem(sys.modules, "ee", ee_module)
        monkeypatch.setitem(sys.modules, "ee.licensing", licensing_module)
        monkeypatch.setitem(sys.modules, "ee.licensing.managed_ai", managed)

        mock_gateway = self._mock_gateway_response("old gateway")
        llm = self._make_llm(org_id="org-123", gateway_client=mock_gateway)
        llm.model_name = "turing_small"

        with patch("agentic_eval.core.llm.llm.litellm") as mock_litellm:
            result = llm._get_completion_content(
                messages=[{"role": "user", "content": "hello"}]
            )

        assert result == "managed ai response"
        assert calls[0]["model"] == "turing_small"
        mock_gateway.chat.completions.create.assert_not_called()
        mock_litellm.completion.assert_not_called()
        assert llm.token_usage["total_tokens"] == 5


_GATEWAY_REQUEST = httpx.Request("POST", "http://gateway.invalid/v1/chat/completions")


def _status_error(cls, status_code):
    return cls(
        f"synthetic status {status_code}",
        response=httpx.Response(status_code, request=_GATEWAY_REQUEST),
        body=None,
    )


# Connection, timeout and gateway 5xx: the only outage a caller may retry.
TRANSPORT_ERRORS = [
    pytest.param(
        lambda: openai.APIConnectionError(request=_GATEWAY_REQUEST), id="connection"
    ),
    pytest.param(
        lambda: openai.APITimeoutError(request=_GATEWAY_REQUEST), id="timeout"
    ),
    pytest.param(lambda: _status_error(openai.InternalServerError, 500), id="500"),
    pytest.param(lambda: _status_error(openai.APIStatusError, 502), id="502"),
    pytest.param(lambda: _status_error(openai.APIStatusError, 503), id="503"),
]

# Auth, other 4xx and unexpected errors: a fault to fix, never an outage.
NON_TRANSPORT_ERRORS = [
    pytest.param(lambda: _status_error(openai.AuthenticationError, 401), id="401"),
    pytest.param(lambda: _status_error(openai.PermissionDeniedError, 403), id="403"),
    pytest.param(lambda: _status_error(openai.BadRequestError, 400), id="400"),
    pytest.param(lambda: RuntimeError("synthetic failure"), id="other"),
]

_PAYLOAD = {
    "model": "protect_toxicity",
    "messages": [{"role": "user", "content": "hello"}],
}


class TestGatewayTransportClassification:
    """The real retry loop against a synthetic gateway client."""

    def _llm(self, gateway_client, api_key=None):
        from agentic_eval.core.llm.llm import LLM

        llm = LLM.__new__(LLM)
        llm.provider = "protect"
        llm.model_name = "protect_toxicity"
        llm.temperature = 0.0
        llm.max_tokens = 20
        llm.api_key = api_key
        llm.org_id = None
        llm._gateway_client = gateway_client
        llm._requires_managed_transport = lambda model=None: False
        llm.GATEWAY_RETRY_BACKOFF = (0, 0, 0)
        return llm

    def _gateway(self, side_effect):
        gateway = MagicMock()
        gateway.chat.completions.create.side_effect = side_effect
        return gateway

    @pytest.mark.parametrize("make_error", TRANSPORT_ERRORS)
    def test_transport_failure_raises_after_every_attempt(self, make_error):
        from agentic_eval.core.llm.llm import LLM, GatewayTransportError

        error = make_error()
        gateway = self._gateway(error)
        with pytest.raises(GatewayTransportError) as raised:
            self._llm(gateway)._try_gateway_completion(
                dict(_PAYLOAD), raise_on_transport_failure=True
            )
        assert gateway.chat.completions.create.call_count == LLM.GATEWAY_MAX_ATTEMPTS
        assert raised.value.__cause__ is error

    @pytest.mark.parametrize("make_error", TRANSPORT_ERRORS)
    def test_transport_failure_returns_none_without_opt_in(self, make_error):
        """Other callers fall back to litellm on None: unchanged."""
        gateway = self._gateway(make_error())
        assert self._llm(gateway)._try_gateway_completion(dict(_PAYLOAD)) is None

    @pytest.mark.parametrize("make_error", NON_TRANSPORT_ERRORS)
    def test_auth_4xx_and_other_errors_are_not_transport(self, make_error):
        from agentic_eval.core.llm.llm import LLM

        gateway = self._gateway(make_error())
        result = self._llm(gateway)._try_gateway_completion(
            dict(_PAYLOAD), raise_on_transport_failure=True
        )
        assert result is None
        assert gateway.chat.completions.create.call_count == LLM.GATEWAY_MAX_ATTEMPTS

    def test_unknown_model_raises_at_once(self):
        """A 404 says that the gateway has no such model: no second try."""
        from agentic_eval.core.llm.llm import GatewayModelUnknownError

        error = _status_error(openai.NotFoundError, 404)
        gateway = self._gateway(error)
        with pytest.raises(GatewayModelUnknownError) as raised:
            self._llm(gateway)._try_gateway_completion(
                dict(_PAYLOAD), raise_on_transport_failure=True
            )
        assert gateway.chat.completions.create.call_count == 1
        assert raised.value.__cause__ is error
        # Other callers fall back to litellm on None: unchanged.
        assert self._llm(gateway)._try_gateway_completion(dict(_PAYLOAD)) is None

    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("GATEWAY_UNREACHABLE", "GatewayTransportError"),
            ("SERVICE_ERROR", "GatewayTransportError"),
            ("GATEWAY_TIMEOUT", "GatewayDeadlineExceeded"),
            (404, "GatewayModelUnknownError"),
            ("NO_ENTERPRISE_LICENSE", "GatewayModelUnknownError"),
            ("FEATURE_DENIED", "GatewayModelUnknownError"),
            ("ACTIVATION_FAILED", "GatewayModelUnknownError"),
            # The activation server did not answer: the next try may work.
            ("ACTIVATION_FAILED temporary", "GatewayTransportError"),
            # Not an outage: the caller keeps the error as it is.
            ("RATE_LIMITED", "ManagedServiceError"),
        ],
    )
    def test_managed_transport_ends_in_the_same_errors(
        self, monkeypatch, code, expected
    ):
        """Protect on a licensed installation of one's own."""
        from ee.licensing.activation_client import ManagedServiceError

        if code == 404:
            response = httpx.Response(404, request=_GATEWAY_REQUEST)
            error = httpx.HTTPStatusError(
                "x", request=_GATEWAY_REQUEST, response=response
            )
        else:
            code, _, temporary = code.partition(" ")
            error = ManagedServiceError(
                code, "http://10.0.0.1 synthetic", temporary=bool(temporary)
            )
        sent = MagicMock(side_effect=error)
        monkeypatch.setattr("ee.licensing.managed_ai.chat_completion", sent)
        llm = self._llm(None)
        llm._requires_managed_transport = lambda model=None: True

        with pytest.raises(Exception) as raised:
            llm._try_gateway_completion(
                dict(_PAYLOAD),
                deadline_monotonic=time.monotonic() + 20,
                raise_on_transport_failure=True,
            )
        assert type(raised.value).__name__ == expected
        assert sent.call_count == 1

        # Without the opt-in a caller gets what the transport raised.
        with pytest.raises(type(error)):
            llm._try_gateway_completion(dict(_PAYLOAD))

    def test_one_non_transport_attempt_is_not_an_outage(self):
        gateway = self._gateway(
            [
                openai.APIConnectionError(request=_GATEWAY_REQUEST),
                _status_error(openai.AuthenticationError, 401),
                openai.APIConnectionError(request=_GATEWAY_REQUEST),
            ]
        )
        result = self._llm(gateway)._try_gateway_completion(
            dict(_PAYLOAD), raise_on_transport_failure=True
        )
        assert result is None

    def test_missing_gateway_client_is_not_transport(self):
        result = self._llm(None)._try_gateway_completion(
            dict(_PAYLOAD), raise_on_transport_failure=True
        )
        assert result is None

    def test_skipped_gateway_with_api_key_is_not_transport(self):
        gateway = self._gateway(openai.APIConnectionError(request=_GATEWAY_REQUEST))
        result = self._llm(
            gateway, api_key="synthetic-not-a-key"
        )._try_gateway_completion(dict(_PAYLOAD), raise_on_transport_failure=True)
        assert result is None
        gateway.chat.completions.create.assert_not_called()

    def test_transport_recovery_returns_the_response(self):
        response = MagicMock()
        gateway = self._gateway(
            [openai.APIConnectionError(request=_GATEWAY_REQUEST), response]
        )
        result = self._llm(gateway)._try_gateway_completion(
            dict(_PAYLOAD), raise_on_transport_failure=True
        )
        assert result is response
