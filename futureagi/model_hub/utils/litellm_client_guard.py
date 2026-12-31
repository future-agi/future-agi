"""Guarded LiteLLM HTTP clients for user-configured custom endpoints.

When a LiteLLM call targets a custom ``api_base`` / ``apiBase`` /
``azure_endpoint``, every TCP connection goes through
``tfc.utils.ssrf_httpx.pinned_client`` / ``pinned_async_client`` (DNS-checked
at connect time, redirects disabled, environment proxies ignored), wrapped in
the client class LiteLLM routes to for that provider and operation. On a
self-hosted install whose operator set a proxy for that endpoint, calls to its
host go through that proxy (``_operator_proxy``); every other host stays pinned.

Azure image generation is the exception: LiteLLM ignores the client it is given
there and builds its own. The call goes only to a Microsoft host, inside
``tenant_endpoint_scope`` (checked connections, no redirects), unless the install
allows private model endpoints. The caller has already run
``check_litellm_payload_credentials`` on the address.
"""

from __future__ import annotations

import os
import re
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import (
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from typing import Any, Literal

import httpx
import litellm
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, HTTPHandler
from openai import AsyncAzureOpenAI, AsyncOpenAI, AzureOpenAI, OpenAI

from model_hub.utils.custom_model_credentials import (
    API_BASE_NOT_ALLOWED,
    AZURE_IMAGE_API_BASE_NOT_ALLOWED,
    AZURE_IMAGE_HOST_SUFFIXES,
    CustomModelCredentialError,
    api_base_url_error,
    model_endpoint_proxy,
    model_name_provider,
    private_model_endpoints_allowed,
)
from tfc.utils.ssrf_guard import EndpointPolicy
from tfc.utils.ssrf_httpx import pinned_async_client, pinned_client, tls_verify

Operation = Literal["completion", "image_generation", "speech", "transcription"]

_ENDPOINT_KEYS = ("api_base", "apiBase", "azure_endpoint")
_DEFAULT_GUARDED_TIMEOUT = httpx.Timeout(600.0, connect=10.0)
_AZURE_V1_API_VERSIONS = frozenset({"v1", "latest", "preview"})
_AZURE_SDK_PROVIDERS = frozenset({"azure", "azure_text"})

# Providers dispatched through LiteLLM's HTTPHandler / AsyncHTTPHandler path
# (BaseLLMHTTPHandler, AnthropicChatCompletion, AzureAnthropicChatCompletion,
# VertexChatCompletion, BedrockConverse, Watsonx) in litellm==1.100.4.
_HTTP_HANDLER_COMPLETION_PROVIDERS = frozenset(
    {
        "a2a",
        "anthropic",
        "azure_ai",
        "bedrock",
        "bedrock_mantle",
        "bytez",
        "cometapi",
        "compactifai",
        "databricks",
        "datarobot",
        "deepseek",
        "fireworks_ai",
        "gdc",
        "gemini",
        "gigachat",
        "groq",
        "heroku",
        "hosted_vllm",
        "huggingface",
        "langflow",
        "langgraph",
        "lemonade",
        "minimax",
        "mistral",
        "oci",
        "ollama",
        "ollama_chat",
        "openrouter",
        "ovhcloud",
        "petals",
        "ragflow",
        "sagemaker_chat",
        "sagemaker_nova",
        "snowflake",
        "together_ai",
        "vercel_ai_gateway",
        "vertex_ai",
        "vertex_ai_beta",
        "watsonx",
        "watsonx_text",
        "xai",
    }
)

# Providers dispatched through OpenAI SDK clients in litellm==1.100.4.
_OPENAI_SDK_COMPLETION_PROVIDERS = frozenset(
    {
        "anyscale",
        "baseten",
        "cerebras",
        "clarifai",
        "custom_openai",
        "deepinfra",
        "litellm_proxy",
        "nebius",
        "nvidia_nim",
        "openai",
        "perplexity",
        "sambanova",
        "text-completion-inception",
        "text-completion-openai",
        "volcengine",
        "wandb",
    }
)

# Completion providers in litellm==1.100.4 whose handler does not forward a
# caller-supplied httpx/OpenAI client (or uses aiohttp/provider SDKs).
_UNGUARDED_COMPLETION_PROVIDERS = frozenset(
    {
        "aiohttp_openai",
        "aleph_alpha",
        "amazon_nova",
        "anthropic_text",
        "cloudflare",
        "cohere",
        "cohere_chat",
        "gradient_ai",
        "maritalk",
        "nlp_cloud",
        "oobabooga",
        "predibase",
        "replicate",
        "sagemaker",
        "sap",
        "text-completion-codestral",
        "triton",
        "vllm",
    }
)

_UNGUARDED_IMAGE_PROVIDERS = frozenset({"azure", "azure_ai"})
# Matched on the raw URL, so no URL parser can read a different host from it:
# plain labels in any case, one of the suffixes, then the end of the host. ASCII
# keeps a letter such as U+017F from matching "s".
_AZURE_IMAGE_BASE = re.compile(
    r"https://(?:[a-z0-9-]+\.)*[a-z0-9-]+"
    rf"(?:{'|'.join(re.escape(suffix) for suffix in AZURE_IMAGE_HOST_SUFFIXES)})"
    r"(?::443)?(?:[/?]|\Z)",
    re.ASCII | re.IGNORECASE,
)
_OPENAI_SDK_IMAGE_PROVIDERS = frozenset({"openai", "litellm_proxy"})
_HTTP_HANDLER_SPEECH_PROVIDERS = frozenset({"elevenlabs", "minimax"})
_UNGUARDED_SPEECH_PROVIDERS = frozenset(
    {"aws_polly", "gemini", "runwayml", "vertex_ai", "vertex_ai_beta"}
)
_UNGUARDED_TRANSCRIPTION_PROVIDERS = frozenset({"bedrock", "nvidia_riva"})


def _operator_proxy(
    endpoint: str,
    transport: type[httpx.HTTPTransport] | type[httpx.AsyncHTTPTransport],
) -> dict[str, Any]:
    """``mounts`` for a pinned client that send requests to ``endpoint``'s host
    through the proxy the operator set for it (``model_endpoint_proxy``), or
    nothing. The proxy connects, so the address is checked here; one that is
    not allowed gets no proxy, and the pinned client refuses it."""
    proxy = model_endpoint_proxy(endpoint)
    if proxy is None or api_base_url_error(endpoint, allow_unresolvable=False):
        return {}
    return {"mounts": {endpoint: transport(verify=tls_verify(), proxy=proxy)}}


class _GuardedHTTPHandler(HTTPHandler):
    """Sync LiteLLM HTTPHandler backed exclusively by a pinned httpx.Client."""

    def __init__(self, pinned: httpx.Client, endpoint: str) -> None:
        self._endpoint = endpoint
        super().__init__(client=pinned)
        self._owns_client = False

    def create_client(self) -> httpx.Client:
        client_kwargs: dict[str, Any] = {}
        if self.timeout is not None:
            client_kwargs["timeout"] = self.timeout
        return pinned_client(
            allow_private=private_model_endpoints_allowed(),
            follow_redirects=False,
            **client_kwargs,
            **_operator_proxy(self._endpoint, httpx.HTTPTransport),
        )

    def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        follow_redirects: bool | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> Any:
        return super().get(
            url,
            params=params,
            headers=headers,
            follow_redirects=False,
            timeout=timeout,
        )


class _GuardedAsyncHTTPHandler(AsyncHTTPHandler):
    """Async LiteLLM HTTPHandler backed exclusively by a pinned httpx.AsyncClient."""

    def __init__(self, pinned: httpx.AsyncClient, endpoint: str) -> None:
        self._endpoint = endpoint
        self._initial_pinned: httpx.AsyncClient | None = pinned
        super().__init__()
        self._owns_client = False

    def create_client(self, *args: Any, **kwargs: Any) -> httpx.AsyncClient:
        if self._initial_pinned is not None:
            client = self._initial_pinned
            self._initial_pinned = None
            return client
        timeout = kwargs.get("timeout")
        if timeout is None and args:
            timeout = args[0]
        client_kwargs: dict[str, Any] = {}
        if timeout is not None:
            client_kwargs["timeout"] = timeout
        return pinned_async_client(
            allow_private=private_model_endpoints_allowed(),
            follow_redirects=False,
            **client_kwargs,
            **_operator_proxy(self._endpoint, httpx.AsyncHTTPTransport),
        )

    async def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        follow_redirects: bool | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> Any:
        return await super().get(
            url,
            params=params,
            headers=headers,
            follow_redirects=False,
            timeout=timeout,
        )


def _extract_endpoint(payload: Mapping[str, Any]) -> str | None:
    for field in _ENDPOINT_KEYS:
        value = payload.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _resolve_effective_provider(
    payload: Mapping[str, Any], provider: str | None
) -> str:
    raw = payload.get("custom_llm_provider") or provider
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    inferred = model_name_provider(payload.get("model"))
    if isinstance(inferred, str) and inferred.strip():
        return inferred.strip().lower()
    return ""


def _model_without_provider_prefix(model: object, effective_provider: str) -> str:
    if not isinstance(model, str):
        return ""
    prefix = f"{effective_provider}/"
    if effective_provider and model.lower().startswith(prefix):
        return model[len(prefix) :]
    return model


def _is_azure_ai_agents_model(model: object) -> bool:
    if not isinstance(model, str):
        return False
    lowered = model.strip().lower()
    if lowered.startswith("azure_ai/"):
        lowered = lowered[len("azure_ai/") :]
    return lowered.startswith("agents/")


def _is_openai_compatible_provider(effective_provider: str) -> bool:
    raw = getattr(litellm, "openai_compatible_providers", ())
    try:
        names = {str(getattr(item, "value", item)).strip().lower() for item in raw}
    except TypeError:
        return False
    return effective_provider in names


def _uses_experimental_openai_http_handler() -> bool:
    raw = os.environ.get("EXPERIMENTAL_OPENAI_BASE_LLM_HTTP_HANDLER", "")
    return raw.strip().lower() in {"1", "t", "true"}


def _uses_responses_api_bridge(
    payload: Mapping[str, Any],
    effective_provider: str,
    endpoint: str,
) -> bool:
    if payload.get("_skip_responses_api_bridge"):
        return False
    model = _model_without_provider_prefix(payload.get("model"), effective_provider)
    if not model:
        return False
    try:
        from litellm.main import responses_api_bridge_check

        model_info, _ = responses_api_bridge_check(
            model=model,
            custom_llm_provider=effective_provider,
            web_search_options=payload.get("web_search_options"),
            tools=payload.get("tools"),
            reasoning_effort=payload.get("reasoning_effort"),
            api_base=endpoint,
        )
        return isinstance(model_info, Mapping) and model_info.get("mode") == "responses"
    except (ImportError, AttributeError, ValueError, TypeError):
        return False


def _client_kind(
    payload: Mapping[str, Any],
    effective_provider: str,
    endpoint: str,
    operation: Operation,
) -> Literal["azure", "openai", "http_handler"] | None:
    """The client class to build, or None to send on LiteLLM's own client."""
    if operation == "image_generation":
        if effective_provider in _UNGUARDED_IMAGE_PROVIDERS:
            if private_model_endpoints_allowed() or _AZURE_IMAGE_BASE.match(endpoint):
                return None
            raise CustomModelCredentialError(AZURE_IMAGE_API_BASE_NOT_ALLOWED)
        if effective_provider in _OPENAI_SDK_IMAGE_PROVIDERS:
            return "openai"
        return "http_handler"

    if operation == "speech":
        if effective_provider == "azure":
            model = _model_without_provider_prefix(
                payload.get("model"), effective_provider
            )
            if model.lower().startswith("speech/"):
                raise CustomModelCredentialError(API_BASE_NOT_ALLOWED)
            return "azure"
        if effective_provider in _UNGUARDED_SPEECH_PROVIDERS:
            raise CustomModelCredentialError(API_BASE_NOT_ALLOWED)
        if effective_provider in _HTTP_HANDLER_SPEECH_PROVIDERS:
            return "http_handler"
        if effective_provider == "openai" or _is_openai_compatible_provider(
            effective_provider
        ):
            return "openai"
        raise CustomModelCredentialError(API_BASE_NOT_ALLOWED)

    if operation == "transcription":
        if effective_provider == "azure":
            return "azure"
        if effective_provider in _UNGUARDED_TRANSCRIPTION_PROVIDERS:
            raise CustomModelCredentialError(API_BASE_NOT_ALLOWED)
        if effective_provider == "openai" or _is_openai_compatible_provider(
            effective_provider
        ):
            return "openai"
        return "http_handler"

    # Chat / text completion routing in litellm==1.100.4.
    if effective_provider in _UNGUARDED_COMPLETION_PROVIDERS:
        raise CustomModelCredentialError(API_BASE_NOT_ALLOWED)
    if effective_provider == "azure_ai" and _is_azure_ai_agents_model(
        payload.get("model")
    ):
        raise CustomModelCredentialError(API_BASE_NOT_ALLOWED)
    if _uses_responses_api_bridge(payload, effective_provider, endpoint):
        return "http_handler"
    if effective_provider in _AZURE_SDK_PROVIDERS:
        return "azure"
    if effective_provider in _HTTP_HANDLER_COMPLETION_PROVIDERS:
        return "http_handler"
    if effective_provider in _OPENAI_SDK_COMPLETION_PROVIDERS or (
        effective_provider and _is_openai_compatible_provider(effective_provider)
    ):
        if _uses_experimental_openai_http_handler():
            return "http_handler"
        return "openai"
    raise CustomModelCredentialError(API_BASE_NOT_ALLOWED)


def _azure_api_version(payload: Mapping[str, Any]) -> str:
    version = payload.get("api_version")
    if isinstance(version, str) and version.strip():
        return version.strip()
    default_version = getattr(litellm, "AZURE_DEFAULT_API_VERSION", "2024-02-01")
    return str(default_version)


def _build_sync_client(
    kind: Literal["azure", "openai", "http_handler"],
    payload: Mapping[str, Any],
    endpoint: str,
    operation: Operation,
    pinned: httpx.Client,
) -> Any:
    if kind == "http_handler":
        return _GuardedHTTPHandler(pinned, endpoint)

    api_key = payload.get("api_key")
    api_key_str = api_key if isinstance(api_key, str) and api_key.strip() else None
    retry_kwargs: dict[str, Any] = (
        {"max_retries": int(payload["num_retries"])}
        if payload.get("num_retries") is not None
        else {}
    )

    if kind == "openai":
        return OpenAI(
            api_key=api_key_str or "",
            base_url=endpoint,
            http_client=pinned,
            **retry_kwargs,
        )

    api_version = _azure_api_version(payload)
    if operation != "transcription" and api_version in _AZURE_V1_API_VERSIONS:
        v1_base = f"{endpoint.rstrip('/')}/openai/v1/"
        return OpenAI(
            api_key=api_key_str or "",
            base_url=v1_base,
            http_client=pinned,
            **retry_kwargs,
        )

    azure_ad_token = payload.get("azure_ad_token")
    ad_token_str = (
        azure_ad_token
        if api_key_str is None
        and isinstance(azure_ad_token, str)
        and azure_ad_token.strip()
        else None
    )
    if "/openai/deployments" in endpoint:
        if api_key_str is not None:
            return AzureOpenAI(
                base_url=endpoint,
                api_version=api_version,
                api_key=api_key_str,
                http_client=pinned,
                **retry_kwargs,
            )
        return AzureOpenAI(
            base_url=endpoint,
            api_version=api_version,
            azure_ad_token=ad_token_str,
            http_client=pinned,
            **retry_kwargs,
        )
    if api_key_str is not None:
        return AzureOpenAI(
            azure_endpoint=endpoint,
            api_version=api_version,
            api_key=api_key_str,
            http_client=pinned,
            **retry_kwargs,
        )
    return AzureOpenAI(
        azure_endpoint=endpoint,
        api_version=api_version,
        azure_ad_token=ad_token_str,
        http_client=pinned,
        **retry_kwargs,
    )


def _build_async_client(
    kind: Literal["azure", "openai", "http_handler"],
    payload: Mapping[str, Any],
    endpoint: str,
    operation: Operation,
    pinned: httpx.AsyncClient,
) -> Any:
    if kind == "http_handler":
        return _GuardedAsyncHTTPHandler(pinned, endpoint)

    api_key = payload.get("api_key")
    api_key_str = api_key if isinstance(api_key, str) and api_key.strip() else None
    retry_kwargs: dict[str, Any] = (
        {"max_retries": int(payload["num_retries"])}
        if payload.get("num_retries") is not None
        else {}
    )

    if kind == "openai":
        return AsyncOpenAI(
            api_key=api_key_str or "",
            base_url=endpoint,
            http_client=pinned,
            **retry_kwargs,
        )

    api_version = _azure_api_version(payload)
    if operation != "transcription" and api_version in _AZURE_V1_API_VERSIONS:
        v1_base = f"{endpoint.rstrip('/')}/openai/v1/"
        return AsyncOpenAI(
            api_key=api_key_str or "",
            base_url=v1_base,
            http_client=pinned,
            **retry_kwargs,
        )

    azure_ad_token = payload.get("azure_ad_token")
    ad_token_str = (
        azure_ad_token
        if api_key_str is None
        and isinstance(azure_ad_token, str)
        and azure_ad_token.strip()
        else None
    )
    if "/openai/deployments" in endpoint:
        if api_key_str is not None:
            return AsyncAzureOpenAI(
                base_url=endpoint,
                api_version=api_version,
                api_key=api_key_str,
                http_client=pinned,
                **retry_kwargs,
            )
        return AsyncAzureOpenAI(
            base_url=endpoint,
            api_version=api_version,
            azure_ad_token=ad_token_str,
            http_client=pinned,
            **retry_kwargs,
        )
    if api_key_str is not None:
        return AsyncAzureOpenAI(
            azure_endpoint=endpoint,
            api_version=api_version,
            api_key=api_key_str,
            http_client=pinned,
            **retry_kwargs,
        )
    return AsyncAzureOpenAI(
        azure_endpoint=endpoint,
        api_version=api_version,
        azure_ad_token=ad_token_str,
        http_client=pinned,
        **retry_kwargs,
    )


def _azure_image_scope() -> AbstractContextManager[Any]:
    """Make the client LiteLLM builds for an Azure image call a checked one that
    follows no redirects. An install that allows private model endpoints keeps
    LiteLLM's own client."""
    if private_model_endpoints_allowed():
        return nullcontext()
    from model_hub.utils.model_endpoints import tenant_endpoint_scope

    return tenant_endpoint_scope(EndpointPolicy.PUBLIC_ONLY)


@contextmanager
def guarded_litellm_client(
    payload: Mapping[str, Any],
    *,
    provider: str | None = None,
    operation: Operation = "completion",
) -> Iterator[dict[str, Any]]:
    """Yield ``{"client": ...}`` backed by a pinned ``httpx.Client`` when
    ``payload`` carries a custom endpoint, else an empty dict. An allowed Azure
    image call also gets an empty dict."""
    endpoint = _extract_endpoint(payload)
    if endpoint is None or "client" in payload:
        yield {}
        return
    effective_provider = _resolve_effective_provider(payload, provider)
    kind = _client_kind(payload, effective_provider, endpoint, operation)
    if kind is None:
        with _azure_image_scope():
            yield {}
        return
    pinned = pinned_client(
        allow_private=private_model_endpoints_allowed(),
        follow_redirects=False,
        timeout=_DEFAULT_GUARDED_TIMEOUT,
        **_operator_proxy(endpoint, httpx.HTTPTransport),
    )
    try:
        client = _build_sync_client(kind, payload, endpoint, operation, pinned)
        yield {"client": client}
    finally:
        pinned.close()


@asynccontextmanager
async def async_guarded_litellm_client(
    payload: Mapping[str, Any],
    *,
    provider: str | None = None,
    operation: Operation = "completion",
) -> AsyncIterator[dict[str, Any]]:
    """Yield ``{"client": ...}`` backed by a pinned ``httpx.AsyncClient`` when
    ``payload`` carries a custom endpoint, else an empty dict. An allowed Azure
    image call also gets an empty dict."""
    endpoint = _extract_endpoint(payload)
    if endpoint is None or "client" in payload:
        yield {}
        return
    effective_provider = _resolve_effective_provider(payload, provider)
    kind = _client_kind(payload, effective_provider, endpoint, operation)
    if kind is None:
        with _azure_image_scope():
            yield {}
        return
    pinned = pinned_async_client(
        allow_private=private_model_endpoints_allowed(),
        follow_redirects=False,
        timeout=_DEFAULT_GUARDED_TIMEOUT,
        **_operator_proxy(endpoint, httpx.AsyncHTTPTransport),
    )
    try:
        client = _build_async_client(kind, payload, endpoint, operation, pinned)
        yield {"client": client}
    finally:
        await pinned.aclose()
