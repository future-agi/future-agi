"""Legacy custom-model execution uses the bounded endpoint transport."""

import socket
import time
from unittest.mock import MagicMock, patch

import pytest

from model_hub.services.custom_endpoint import MAX_RESPONSE_BYTES

PUBLIC_IP = "93.184.216.34"
ENDPOINT = "https://model.example/v1/chat/completions"


def answers(*ips):
    return [
        (
            socket.AF_INET6 if ":" in ip else socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            (ip, 443),
        )
        for ip in ips
    ]


def runner():
    from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt

    instance = object.__new__(RunPrompt)
    instance.organization_id = "organization"
    instance.model = "custom-model"
    return instance


def payload():
    return {
        "custom_llm_provider": "custom",
        "api_key": {"api_base": ENDPOINT, "headers": {"X-Key": "secret"}},
        "messages": [{"role": "user", "content": "hello"}],
    }


def custom_model_missing():
    from model_hub.models.custom_models import CustomAIModel

    return CustomAIModel.DoesNotExist


@pytest.mark.parametrize("ip", ["127.0.0.1", "::1", "169.254.169.254"])
def test_legacy_execution_rejects_nonpublic_dns_answers(ip):
    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo", return_value=answers(ip)),
        patch("model_hub.services.custom_endpoint._open_pinned_pool") as open_pool,
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response."
            "CustomAIModel.objects.get",
            side_effect=custom_model_missing(),
        ),
    ):
        result, value_info, status = runner()._custom_model_response(
            payload(), time.time()
        )

    assert status == "error"
    assert value_info == {}
    assert "refused or unavailable" in result
    open_pool.assert_not_called()


@pytest.mark.parametrize("status_code", [301, 302, 307, 308])
def test_legacy_execution_refuses_redirects(status_code):
    response = MagicMock(status=status_code, headers={"Location": ENDPOINT})
    pool = MagicMock()
    pool.request.return_value = response
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=answers(PUBLIC_IP),
        ),
        patch(
            "model_hub.services.custom_endpoint._open_pinned_pool", return_value=pool
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response."
            "CustomAIModel.objects.get",
            side_effect=custom_model_missing(),
        ),
    ):
        result, value_info, status = runner()._custom_model_response(
            payload(), time.time()
        )

    assert status == "error"
    assert value_info == {}
    assert "redirects are not supported" in result
    response.read1.assert_not_called()
    assert pool.request.call_args.kwargs["redirect"] is False


def test_legacy_execution_rejects_oversized_response():
    response = MagicMock(status=200, headers={})
    response.read1.side_effect = [b"x" * MAX_RESPONSE_BYTES, b"x"]
    pool = MagicMock()
    pool.request.return_value = response
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=answers(PUBLIC_IP),
        ),
        patch(
            "model_hub.services.custom_endpoint._open_pinned_pool", return_value=pool
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response."
            "CustomAIModel.objects.get",
            side_effect=custom_model_missing(),
        ),
    ):
        result, value_info, status = runner()._custom_model_response(
            payload(), time.time()
        )

    assert status == "error"
    assert value_info == {}
    assert "exceeds the 4 MiB limit" in result
    assert response.read1.call_count == 2


def test_legacy_execution_accepts_public_endpoint_response():
    response = MagicMock(status=200, headers={})
    response.read1.side_effect = [b'{"output":"ok"}', b""]
    pool = MagicMock()
    pool.request.return_value = response
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=answers(PUBLIC_IP),
        ),
        patch(
            "model_hub.services.custom_endpoint._open_pinned_pool", return_value=pool
        ),
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response."
            "CustomAIModel.objects.get",
            side_effect=custom_model_missing(),
        ),
    ):
        result, value_info, status = runner()._custom_model_response(
            payload(), time.time()
        )

    assert status == "completed"
    assert result == '{"output":"ok"}'
    assert value_info["data"] == {"response": result}
    assert pool.request.call_args.args == ("POST", "/v1/chat/completions")
    assert pool.request.call_args.kwargs["redirect"] is False
