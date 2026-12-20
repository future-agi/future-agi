from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

from ee.licensing.activation_client import (
    MANAGED_STREAM_TIMEOUT_SECONDS,
    ManagedServiceError,
    call_managed_service,
    dispatch_managed_request,
    dispatch_managed_stream,
    join_gateway_path,
    stream_managed_service,
)


def is_managed_model(model: object) -> bool:
    value = str(model or "")
    return (
        value == "falcon_ai"
        or value.startswith("turing_")
        or value.startswith("protect")
    )


def service_for_model(model: object) -> str | None:
    value = str(model or "")
    if value == "falcon_ai":
        return "falcon"
    if value.startswith("turing_"):
        return "turing"
    if value.startswith("protect"):
        return "protect"
    return None


def _cloud_gateway_credentials() -> tuple[str, str]:
    from ee.usage.services.gateway_llm_client import _get_setting

    base_url = _get_setting("AGENTCC_INTERNAL_URL", "http://agentcc-gateway:8080")
    api_key = _get_setting("AGENTCC_INTERNAL_API_KEY")
    if not api_key:
        raise ManagedServiceError(
            "GATEWAY_UNCONFIGURED",
            "AGENTCC_INTERNAL_API_KEY is not configured for managed AI",
        )
    return base_url, api_key


def _cloud_chat_completion(
    payload: dict[str, Any],
    *,
    path: str,
    timeout: float,
    deadline_monotonic: float | None = None,
) -> dict[str, Any]:
    """Managed completion on cloud.

    Cloud deployments carry no ``EE_LICENSE_KEY``, so the self-hosted
    activation-token exchange in ``call_managed_service`` never yields a
    usable token. The gateway is internal here, so we authenticate with
    ``AGENTCC_INTERNAL_API_KEY`` — mirroring the ``vertex_ai``/``turing_*``
    internal-key branch in ``FalconLLMClient``.

    Shares the transport + error mapping with ``call_managed_service`` via
    ``dispatch_managed_request`` so the two paths cannot drift. Only the 401
    handling differs: here it means a bad internal key, not a stale
    activation token, so it deliberately does not touch the EE token cache.
    """
    base_url, api_key = _cloud_gateway_credentials()

    def _on_unauthorized() -> None:
        raise ManagedServiceError(
            "GATEWAY_UNAUTHORIZED",
            "Managed AI gateway rejected the internal API key",
        )

    return dispatch_managed_request(
        url=join_gateway_path(base_url, path),
        api_key=api_key,
        json_body=payload,
        timeout=timeout,
        on_unauthorized=_on_unauthorized,
        deadline_monotonic=deadline_monotonic,
    )


def chat_completion(
    payload: dict[str, Any],
    *,
    timeout: float | None = None,
    deadline_monotonic: float | None = None,
) -> dict[str, Any]:
    """``timeout`` overrides the transport's own default for callers that
    know how long their completions run."""
    model = payload.get("model")
    if not is_managed_model(model):
        raise ValueError(f"Model {model!r} is not a FutureAGI-managed model")

    from ee.usage.deployment import DeploymentMode

    if DeploymentMode.is_cloud():
        return _cloud_chat_completion(
            payload,
            path="/v1/chat/completions",
            # Matches the shared gateway client (gateway_llm_client). A managed
            # agent turn with a large max_tokens routinely runs well past the
            # 30s default, so use the same generous ceiling rather than let a
            # slow-but-valid completion trip a transport timeout.
            timeout=300.0 if timeout is None else timeout,
            deadline_monotonic=deadline_monotonic,
        )
    return call_managed_service(
        path="/v1/chat/completions",
        json_body=payload,
        deadline_monotonic=deadline_monotonic,
        **({} if timeout is None else {"timeout": timeout}),
    )


async def stream_chat_completion(
    payload: dict[str, Any],
) -> AsyncGenerator[dict[str, Any], None]:
    model = payload.get("model")
    if not is_managed_model(model):
        raise ValueError(f"Model {model!r} is not a FutureAGI-managed model")

    from ee.usage.deployment import DeploymentMode

    if not DeploymentMode.is_cloud():
        async with aclosing(stream_managed_service(json_body=payload)) as stream:
            async for chunk in stream:
                yield chunk
        return

    base_url, api_key = _cloud_gateway_credentials()

    def _on_unauthorized() -> None:
        raise ManagedServiceError(
            "GATEWAY_UNAUTHORIZED",
            "Managed AI gateway rejected the internal API key",
        )

    async with aclosing(
        dispatch_managed_stream(
            url=join_gateway_path(base_url, "/v1/chat/completions"),
            api_key=api_key,
            json_body=payload,
            timeout=MANAGED_STREAM_TIMEOUT_SECONDS,
            on_unauthorized=_on_unauthorized,
        )
    ) as stream:
        async for chunk in stream:
            yield chunk


def response_content(response: dict[str, Any]) -> str:
    choices = response.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    return message.get("content") or ""


def response_usage(response: dict[str, Any]) -> dict[str, int]:
    usage = response.get("usage") or {}
    return {
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or 0),
    }
