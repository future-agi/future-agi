"""Tests for internal gateway URL normalization and HTTP 404 error handling."""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from agentic_eval.core.llm.completion_result import extract_provider_refusal
from ee.evals.llm.agent_evaluator.context.client import EvalLLMClient
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.licensing.activation_client import (
    dispatch_managed_request,
    dispatch_managed_stream,
    join_gateway_path,
)
from ee.licensing.managed_ai import chat_completion, stream_chat_completion
from ee.usage.services.gateway_llm_client import _openai_v1_base_url


class _StreamResponse:
    def __init__(self, status_code: int, body: bytes = b"404 page not found"):
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self._body = body
        self.request = httpx.Request(
            "POST", "http://agentcc-gateway:8080/v1/chat/completions"
        )
        self.text = body.decode("utf-8", errors="replace")

    async def aread(self) -> bytes:
        return self._body

    async def aiter_lines(self):
        if False:
            yield ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _StreamClient:
    def __init__(self, response: _StreamResponse):
        self._response = response
        self.requested_urls: list[str] = []

    def stream(self, method: str, url: str, **kwargs):
        self.requested_urls.append(url)
        return self._response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.mark.parametrize(
    ("api_url", "expected"),
    [
        (
            "http://agentcc-gateway:8080",
            "http://agentcc-gateway:8080/v1/chat/completions",
        ),
        (
            "http://agentcc-gateway:8080/",
            "http://agentcc-gateway:8080/v1/chat/completions",
        ),
        (
            "http://agentcc-gateway:8080/v1",
            "http://agentcc-gateway:8080/v1/chat/completions",
        ),
        (
            "http://agentcc-gateway:8080/v1/",
            "http://agentcc-gateway:8080/v1/chat/completions",
        ),
        (
            "http://agentcc-gateway:8080/v1/chat/completions",
            "http://agentcc-gateway:8080/v1/chat/completions",
        ),
        (
            "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/p/locations/us-central1/endpoints/openapi",
            "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/p/locations/us-central1/endpoints/openapi/chat/completions",
        ),
    ],
)
def test_falcon_llm_client_normalizes_chat_completions_url(api_url, expected):
    client = FalconLLMClient(provider="vertex_ai", api_url=api_url, api_key="k")
    assert client._openai_chat_completions_url() == expected


def test_an_operators_own_address_ending_in_openai_takes_v1(monkeypatch):
    monkeypatch.setenv("FALCON_AI_LLM_URL", "https://proxy.example/openai")
    monkeypatch.setenv("OPENAI_API_KEY", "server-key")
    client = FalconLLMClient(provider="openai", model="gpt-4o")
    assert client._openai_chat_completions_url() == (
        "https://proxy.example/openai/v1/chat/completions"
    )
    # The address used with a saved Gemini key is complete as it is.
    google = "https://generativelanguage.googleapis.com/v1beta/openai"
    saved = FalconLLMClient(
        provider="vertex_ai",
        api_url=google,
        api_key="saved-key",
        require_explicit_credentials=True,
    )
    assert saved._openai_chat_completions_url() == f"{google}/chat/completions"


@pytest.mark.parametrize(
    ("api_url", "expected"),
    [
        ("https://api.anthropic.com", "https://api.anthropic.com/v1/messages"),
        ("https://api.anthropic.com/v1", "https://api.anthropic.com/v1/messages"),
        ("https://api.anthropic.com/v1/", "https://api.anthropic.com/v1/messages"),
        (
            "https://api.anthropic.com/v1/messages",
            "https://api.anthropic.com/v1/messages",
        ),
    ],
)
def test_falcon_llm_client_normalizes_anthropic_messages_url(api_url, expected):
    client = FalconLLMClient(provider="anthropic", api_url=api_url, api_key="k")
    assert client._anthropic_messages_url() == expected


def test_eval_llm_client_strips_duplicate_v1_from_internal_gateway_env(monkeypatch):
    monkeypatch.setenv("AGENTCC_INTERNAL_URL", "http://agentcc-gateway:8080/v1")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-key")
    client = EvalLLMClient(provider="vertex_ai", model="vertex_ai/gemini-3.7-flash")
    assert (
        client._openai_chat_completions_url()
        == "http://agentcc-gateway:8080/v1/chat/completions"
    )


@pytest.mark.parametrize(
    ("base_url", "path", "expected"),
    [
        (
            "http://agentcc-gateway:8080",
            "/v1/chat/completions",
            "http://agentcc-gateway:8080/v1/chat/completions",
        ),
        (
            "http://agentcc-gateway:8080/v1",
            "/v1/chat/completions",
            "http://agentcc-gateway:8080/v1/chat/completions",
        ),
        (
            "http://agentcc-gateway:8080/v1/",
            "/v1/chat/completions",
            "http://agentcc-gateway:8080/v1/chat/completions",
        ),
    ],
)
def test_join_gateway_path_avoids_double_v1(base_url, path, expected):
    assert join_gateway_path(base_url, path) == expected


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("http://agentcc-gateway:8080", "http://agentcc-gateway:8080/v1"),
        ("http://agentcc-gateway:8080/", "http://agentcc-gateway:8080/v1"),
        ("http://agentcc-gateway:8080/v1", "http://agentcc-gateway:8080/v1"),
        ("http://agentcc-gateway:8080/v1/", "http://agentcc-gateway:8080/v1"),
    ],
)
def test_openai_v1_base_url_avoids_double_v1(base_url, expected):
    assert _openai_v1_base_url(base_url) == expected


def test_managed_chat_completion_normalizes_trailing_v1_on_cloud(monkeypatch):
    monkeypatch.setenv("AGENTCC_INTERNAL_URL", "http://agentcc-gateway:8080/v1")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-key")
    captured: dict[str, str] = {}

    def _fake_post(url, **kwargs):
        captured["url"] = url
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "ok"}}]},
            request=httpx.Request("POST", url),
        )

    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch(
            "tracer.services.background_transport.httpx_post", side_effect=_fake_post
        ),
    ):
        result = chat_completion({"model": "turing_flash", "messages": []})

    assert captured["url"] == "http://agentcc-gateway:8080/v1/chat/completions"
    assert result["choices"][0]["message"]["content"] == "ok"


@pytest.mark.asyncio
async def test_managed_stream_chat_completion_normalizes_trailing_v1_on_cloud(
    monkeypatch,
):
    monkeypatch.setenv("AGENTCC_INTERNAL_URL", "http://agentcc-gateway:8080/v1")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-key")
    stream_client = _StreamClient(_StreamResponse(404, b"404 page not found"))

    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch("httpx.AsyncClient", return_value=stream_client),
        pytest.raises(httpx.HTTPStatusError) as exc_info,
    ):
        async for _ in stream_chat_completion({"model": "falcon_ai", "messages": []}):
            pass

    assert stream_client.requested_urls == [
        "http://agentcc-gateway:8080/v1/chat/completions"
    ]
    assert exc_info.value.response.status_code == 404
    assert "route or model not found" in str(exc_info.value)
    assert "agentcc-gateway" not in str(exc_info.value)


def test_dispatch_managed_request_raises_actionable_404_instead_of_json_error():
    url = "http://agentcc-gateway:8080/v1/chat/completions"
    resp = httpx.Response(
        404,
        content=b"404 page not found",
        request=httpx.Request("POST", url),
    )
    with (
        patch("tracer.services.background_transport.httpx_post", return_value=resp),
        pytest.raises(httpx.HTTPStatusError) as exc_info,
    ):
        dispatch_managed_request(
            url=url,
            api_key="internal-key",
            json_body={"model": "turing_flash", "messages": []},
            timeout=30.0,
            on_unauthorized=lambda: None,
        )

    assert exc_info.value.response.status_code == 404
    assert "route or model not found" in str(exc_info.value)
    assert "agentcc-gateway" not in str(exc_info.value)
    refusal = extract_provider_refusal(exc_info.value)
    assert refusal is not None
    assert refusal[0] == 404


@pytest.mark.asyncio
async def test_dispatch_managed_stream_404_preserves_refusal_reason():
    stream_client = _StreamClient(
        _StreamResponse(404, b'{"error": {"message": "model alias not found"}}')
    )
    with (
        patch("httpx.AsyncClient", return_value=stream_client),
        pytest.raises(httpx.HTTPStatusError) as exc_info,
    ):
        async for _ in dispatch_managed_stream(
            url="http://agentcc-gateway:8080/v1/chat/completions",
            api_key="internal-key",
            json_body={"model": "falcon_ai", "messages": []},
            timeout=30.0,
            on_unauthorized=lambda: None,
        ):
            pass

    assert exc_info.value.response.status_code == 404
    assert "route or model not found" in str(exc_info.value)
    refusal = extract_provider_refusal(exc_info.value)
    assert refusal is not None
    assert refusal[0] == 404
    assert "model alias not found" in refusal[1]


def test_managed_request_rejects_3xx_redirect_without_json_decode(monkeypatch):
    import httpx

    from ee.licensing.activation_client import dispatch_managed_request

    redirect_resp = httpx.Response(
        307,
        headers={"Location": "http://internal-redirect.local/v1/chat/completions"},
        content=b"",
        request=httpx.Request(
            "POST", "http://agentcc-gateway.internal:8080/v1/chat/completions"
        ),
    )
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: redirect_resp)

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        dispatch_managed_request(
            url="http://agentcc-gateway.internal:8080/v1/chat/completions",
            api_key="test-key",
            json_body={"model": "gpt-4o-mini", "messages": []},
            timeout=5.0,
            on_unauthorized=lambda: None,
        )

    assert exc_info.value.response.status_code == 307
    assert "agentcc-gateway.internal" not in str(exc_info.value)


def test_managed_stream_rejects_3xx_redirect():
    import asyncio

    import httpx

    from ee.licensing.activation_client import _raise_for_unmapped_status

    redirect_resp = httpx.Response(
        307,
        headers={"Location": "http://internal-redirect.local/v1/chat/completions"},
        content=b"",
        request=httpx.Request(
            "POST", "http://agentcc-gateway.internal:8080/v1/chat/completions"
        ),
    )

    class _FakeStreamCtx:
        async def __aenter__(self):
            return redirect_resp

        async def __aexit__(self, *args):
            return False

    async def _run():
        async with _FakeStreamCtx() as resp:
            _raise_for_unmapped_status(resp)

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        asyncio.run(_run())

    assert exc_info.value.response.status_code == 307
    assert "agentcc-gateway.internal" not in str(exc_info.value)


def test_extract_provider_refusal_redacts_internal_urls_from_404_body():
    import httpx

    from agentic_eval.core.llm.completion_result import extract_provider_refusal
    from ee.licensing.activation_client import _raise_for_unmapped_status

    resp = httpx.Response(
        404,
        json={
            "error": {
                "message": "route http://agentcc-gateway.internal:8080/v1/chat/completions not found"
            }
        },
        request=httpx.Request(
            "POST", "http://agentcc-gateway.internal:8080/v1/chat/completions"
        ),
    )

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        _raise_for_unmapped_status(resp)

    extracted = extract_provider_refusal(exc_info.value)
    assert extracted is not None
    status_code, msg = extracted
    assert status_code == 404
    assert "agentcc-gateway.internal" not in msg
    assert "http://" not in msg
    assert "[redacted-url]" in msg


def test_raise_for_unmapped_status_404_log_omits_internal_host_port_and_path():
    from unittest.mock import patch

    import httpx

    from ee.licensing import activation_client

    resp = httpx.Response(
        404,
        json={"error": {"message": "not found"}},
        request=httpx.Request(
            "POST", "http://agentcc-gateway.internal:8080/v1/chat/completions"
        ),
    )

    with (
        patch.object(activation_client.logger, "warning") as mock_warning,
        pytest.raises(httpx.HTTPStatusError) as exc_info,
    ):
        activation_client._raise_for_unmapped_status(resp)

    assert exc_info.value.response.status_code == 404
    assert "agentcc-gateway.internal" not in str(exc_info.value)
    mock_warning.assert_called_once_with(
        "managed_gateway_http_error",
        status_code=404,
        category="not_found",
    )
    rendered = f"{mock_warning.call_args.args!r} {mock_warning.call_args.kwargs!r}"
    assert "agentcc-gateway.internal" not in rendered
    assert "8080" not in rendered
    assert "/v1/chat/completions" not in rendered


def test_stream_openai_404_warning_log_omits_internal_route_path():
    import asyncio
    from unittest.mock import patch

    import httpx

    from ee.falcon_ai import llm_client

    client = llm_client.FalconLLMClient(
        provider="openai",
        model="gpt-4o-mini",
        api_url="http://agentcc-gateway.internal:8080/v1",
        api_key="test-key",
    )
    resp = httpx.Response(
        404,
        content=b"404 page not found",
        request=httpx.Request(
            "POST", "http://agentcc-gateway.internal:8080/v1/chat/completions"
        ),
    )

    class _FakeStreamResp:
        status_code = 404
        request = resp.request

        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        async def aread(self) -> bytes:
            return b"404 page not found"

        def raise_for_status(self) -> None:
            resp.raise_for_status()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeAsyncClient:
        def stream(self, *args, **kwargs):
            return _FakeStreamResp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    async def _run():
        async for _ in client._stream_openai([{"role": "user", "content": "hi"}]):
            pass

    with (
        patch.object(llm_client.httpx, "AsyncClient", return_value=_FakeAsyncClient()),
        patch.object(llm_client.logger, "warning") as mock_warning,
        pytest.raises(httpx.HTTPStatusError),
    ):
        asyncio.run(_run())

    mock_warning.assert_called_once_with(
        "llm_client_endpoint_or_model_not_found",
        provider="openai",
        model="gpt-4o-mini",
        status_code=404,
        category="not_found",
    )
    rendered = f"{mock_warning.call_args.args!r} {mock_warning.call_args.kwargs!r}"
    assert "agentcc-gateway.internal" not in rendered
    assert "8080" not in rendered
    assert "/v1/chat/completions" not in rendered
