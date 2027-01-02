import asyncio
import base64
import json
import os
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import copy
from functools import wraps
from types import SimpleNamespace
from typing import Any

import anthropic
import boto3
import httpx
import litellm
import requests
import structlog
from anthropic import AnthropicBedrock, AsyncAnthropic, AsyncAnthropicBedrock
from clickhouse_driver import Client
from clickhouse_driver.errors import ErrorCodes, ServerException
from google import genai
from google.genai.types import HttpOptions
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    OpenAI,
)

from agentic_eval.core.database.ch_vector import get_clickhouse_client_kwargs
from agentic_eval.core.llm import direct_metering
from agentic_eval.core.llm.audio_utils import (
    preprocess_messages_for_provider,
)
from agentic_eval.core.llm.completion_result import (
    EmptyCompletionError,
    ProviderRequestRefusalError,
    _extract_status_code,
    _walk_exception_chain,
    extract_provider_refusal,
    is_blank,
    is_model_unreachable,
    require_choice,
    sanitize_provider_refusal_message,
)
from agentic_eval.core.llm.protect_deadline import current_protect_deadline
from agentic_eval.core.llm.provider_keys import (
    ProviderKeyMissingError,
    optional_provider_key,
    required_provider_key,
)
from agentic_eval.core.utils.functions import download_image_to_base64
from agentic_eval.core.utils.model_config import ModelConfigs
from agentic_eval.core.utils.reasoning_capabilities import (
    is_claude_model,
    is_openai_reasoning_model,
    parse_reasoning_effort,
    resolve_reasoning_effort_for_model,
)
from agentic_eval.core_evals.fi_utils.exceptions import UpstreamUnavailableError
from agentic_eval.core_evals.fi_utils.token_count_helper import (
    billable_count,
    cached_prompt_tokens,
    calculate_total_cost,
    cost_is_unknown,
)
from model_hub.utils.azure_endpoints import normalize_azure_custom_model_config
from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    AWS_CREDENTIALS_REQUIRED,
    PROVIDER_UNKNOWN,
    VERTEX_CREDENTIALS_REQUIRED,
    VERTEX_SIGN_IN_FAILED,
    CustomModelCredentialError,
    api_key_kwargs,
    aws_credential_kwargs,
    check_litellm_payload_credentials,
    has_aws_credentials,
    has_bedrock_api_key,
    is_filled_secret,
    is_secret_reference,
    literal_azure_ad_token,
    log_dropped_credential_fields,
    service_account_info,
    vertex_location,
    vertex_sign_in_failed,
    vertex_token_exchange_error,
)
from model_hub.utils.litellm_client_guard import guarded_litellm_client
from tfc.ee_stub import _ee_stub

try:
    from ee.prompts.protect_prompts import (
        PROTECT_FLASH_PROMPT_TEMPLATE,
        build_mm_messages_for_protect,
    )
except ImportError:
    PROTECT_FLASH_PROMPT_TEMPLATE = ""
    build_mm_messages_for_protect = _ee_stub("build_mm_messages_for_protect")

try:
    from ee.prompts.eval_prompts import AUDIO_AGENT_LLM_SYSTEM_INSTRUCTION
except ImportError:
    AUDIO_AGENT_LLM_SYSTEM_INSTRUCTION = ""
from agentic_eval.core_evals.fi_utils.evals_result import BatchRunResult
from model_hub.utils import call_websocket
from tfc.telemetry import wrap_for_thread
from tfc.utils.storage import (
    OwnStorageAudioRefused,
    download_audio_from_url,
    names_own_storage,
    read_own_storage_audio,
    upload_image_to_s3,
)

logger = structlog.get_logger(__name__)

# _record_call's default cost_response: the response its usage is counted from.
_SAME_RESPONSE = object()

# executor = ThreadPoolExecutor(max_workers=10)

# Constants
MAX_RETRIES = 3
RETRY_DELAY = 5  # seconds
LITELLM_REQUEST_TIMEOUT = (
    300  # 5 min — prevents indefinite hangs on rate-limit / stalled connections
)
LITELLM_NUM_RETRIES = 3
LITELLM_RETRY_STRATEGY = "exponential_backoff_retry"
DEFAULT_MAX_TOKENS = 8100
DEFAULT_TEMPERATURE = 0.7

# Type aliases
AudioInput = str | bytes
LogData = dict[str, Any]
Message = dict[str, Any]
Messages = list[Message]
Payload = dict[str, Any]


class GatewayTransportError(Exception):
    """Every gateway attempt failed in transport: connection error, timeout,
    or an HTTP 5xx from the gateway. Raised by ``_try_gateway_completion``
    only when its caller opts in; a 4xx/auth error, a missing gateway client
    or a skipped gateway is never this error."""


class GatewayModelUnknownError(Exception):
    """The gateway has no model of the requested name (404), or this
    installation may not use it. Raised by ``_try_gateway_completion`` under
    the same opt-in, without a retry."""


_MANAGED_NOT_SET_UP = frozenset(
    {
        "NO_ENTERPRISE_LICENSE",
        "FEATURE_DENIED",
        "ACTIVATION_FAILED",
        "GATEWAY_UNAUTHORIZED",
        "GATEWAY_UNCONFIGURED",
    }
)


def _managed_failure(
    exc: BaseException,
) -> GatewayModelUnknownError | GatewayTransportError | None:
    """The typed error for a managed call that got no answer, else None."""
    status_code = getattr(getattr(exc, "response", None), "status_code", None)
    not_set_up = getattr(exc, "code", None) in _MANAGED_NOT_SET_UP
    if status_code == 404 or (not_set_up and not getattr(exc, "temporary", False)):
        return GatewayModelUnknownError("managed gateway cannot serve the model")
    if is_model_unreachable(exc):
        return GatewayTransportError("managed gateway gave no answer")
    return None


def _is_gateway_transport_error(exc: BaseException) -> bool:
    """Connection failure, timeout (``APITimeoutError`` is an
    ``APIConnectionError``) or a gateway 5xx. The builtin ``TimeoutError``
    is not one: ``_try_gateway_completion`` raises it for its own deadline."""
    if isinstance(exc, APIConnectionError):
        return True
    if isinstance(exc, APIStatusError):
        status_code = getattr(exc, "status_code", None)
        return isinstance(status_code, int) and status_code >= 500
    return False


class GatewayDeadlineExceeded(TimeoutError):
    """The caller's budget expired or the gateway reported a timeout."""


# What a direct Vertex AI request needs from the deployment's environment.
VERTEX_ENV_VARIABLES = ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT")


class VertexCredentialsMissingError(ValueError):
    """A direct Vertex AI request on a deployment without Vertex credentials.

    Configuration, not a provider failure: it is never retried and no fallback
    model is tried."""


def _is_gateway_timeout(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, httpx.TimeoutException, APITimeoutError)):
        return True
    if isinstance(exc, APIStatusError):
        # The gateway's own timeout is a 504. A provider's timeout can be
        # forwarded as a 502 with an OpenAI-compatible error code instead.
        return (
            exc.status_code in (408, 504)
            or exc.type == "gateway_timeout"
            or exc.code in ("gateway_timeout", "upstream_gateway_timeout")
        )
    return False


# No install step creates llm_logs, so a new installation has no such table.
# Once ClickHouse says so, completions stop connecting for it and look again
# after this many seconds.
_LLM_LOGS_RECHECK_SECONDS = 600
_llm_logs_missing_until = 0.0


def log_to_clickhouse(log_data: LogData) -> None:
    """
    Log LLM usage data to ClickHouse database.

    Best-effort: a failure is logged and never raised. Nothing is sent while
    the ``llm_logs`` table is known to be missing.

    Args:
        log_data: Dictionary containing log information including timestamp, model name,
                 service name, request/response bodies, token counts, and response time.
    """
    global _llm_logs_missing_until  # noqa: PLW0603 - one process-wide retry time

    if time.monotonic() < _llm_logs_missing_until:
        return
    try:
        client = Client(**get_clickhouse_client_kwargs())

        query = """
        INSERT INTO llm_logs (
            EventDateTime, EventDate, LLMModelName, ServiceName,
            RequestBody, ResponseBody, RequestTokens, ResponseTokens, ResponseTime
        ) VALUES (
            %(EventDateTime)s, %(EventDate)s, %(LLMModelName)s, %(ServiceName)s,
            %(RequestBody)s, %(ResponseBody)s, %(RequestTokens)s, %(ResponseTokens)s, %(ResponseTime)s
        )
        """

        client.execute(
            query,
            {
                "EventDateTime": log_data["Timestamp"],
                "EventDate": log_data["Timestamp"],
                "LLMModelName": log_data["LLMModelName"],
                "ServiceName": log_data["ServiceName"],
                "RequestBody": str(log_data["RequestBody"]),
                "ResponseBody": str(log_data["ResponseBody"]),
                "RequestTokens": log_data["RequestTokens"],
                "ResponseTokens": log_data["ResponseTokens"],
                "ResponseTime": log_data["ResponseTime"],
            },
        )
    except Exception as e:
        if isinstance(e, ServerException) and e.code == ErrorCodes.UNKNOWN_TABLE:
            _llm_logs_missing_until = time.monotonic() + _LLM_LOGS_RECHECK_SECONDS
            logger.info("llm_usage_log_table_missing")
            return
        logger.exception("Error logging to ClickHouse: %s", str(e))
        # Don't raise the exception to prevent disrupting the main flow
        # but log it for monitoring purposes


def async_log_llm_usage(func):
    """
    Decorator to asynchronously log LLM usage metrics.

    Args:
        func: The function to be decorated.

    Returns:
        Wrapped function that logs usage metrics after execution.
    """

    @wraps(func)
    def wrapper(self, *args, **kwargs):
        start_time = time.time()
        result = func(self, *args, **kwargs)
        end_time = time.time()
        response_time = end_time - start_time

        # Extract prompt from args or kwargs
        prompt = args[0] if args else kwargs.get("messages")

        # Calculate token usage (placeholder for actual token counting)
        request_tokens = 0
        response_tokens = 0

        log_data = {
            "Timestamp": start_time,
            "LLMModelName": self.model_name,
            "ServiceName": self.provider,
            "RequestBody": str(prompt),
            "ResponseBody": str(result),
            "RequestTokens": request_tokens,
            "ResponseTokens": response_tokens,
            "ResponseTime": response_time,
        }

        # Log asynchronously
        log_to_clickhouse(log_data)
        return result

    return wrapper


# Request fields that pin a call to a customer's custom endpoint.
_CUSTOM_ENDPOINT_KEYS = (
    "api_base",
    "base_url",
    "apiBase",
    "azure_endpoint",
)

# Request fields that carry one provider's credentials or routing.
_PROVIDER_ROUTING_KEYS = frozenset(
    {
        "api_key",
        *_CUSTOM_ENDPOINT_KEYS,
        "api_version",
        "api_type",
        "azure",
        "azure_ad_token",
        "azure_ad_token_provider",
        "custom_llm_provider",
        "deployment_id",
        "fallbacks",
        "model_list",
        "organization",
        "vertex_location",
        "vertex_project",
        "vertex_credentials",
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_region_name",
        "aws_session_token",
        "aws_role_name",
        "aws_session_name",
        "aws_external_id",
        "aws_profile_name",
        "aws_web_identity_token",
        "aws_sts_endpoint",
        "aws_bedrock_runtime_endpoint",
        "headers",
        "extra_headers",
        "client",
        "aclient",
    }
)

# What a fallback on the refused request's own provider may take from it. A
# request can carry fields of several providers, so each provider names its own.
_SAME_PROVIDER_ROUTING_KEYS = {
    "vertex_ai": ("vertex_location", "vertex_project", "vertex_credentials"),
    "openai": ("api_key",),
    "anthropic": ("api_key",),
    "openrouter": ("api_key",),
}

# Tried in this order after the Vertex and OpenAI fallbacks, each only when the
# deployment has its key: (provider, model, environment variable).
_ENV_KEY_FALLBACK_SPECS = (
    ("anthropic", "anthropic/claude-sonnet-4-6", "ANTHROPIC_API_KEY"),
    ("openrouter", "openrouter/openai/gpt-4o-mini", "OPENROUTER_API_KEY"),
)
_ENV_KEY_FALLBACK_TEMPERATURE = 0.2
_ENV_KEY_FALLBACK_MAX_TOKENS = 8100


class LLM:
    """
    A class representing a Language Model instance with support for multiple providers.

    This class handles interactions with various LLM providers including OpenAI, Anthropic,
    Groq, Vertex AI, and AWS Bedrock. It provides a unified interface for making requests
    to these services while handling provider-specific configurations and fallbacks.

    Attributes:
        provider (str): The LLM provider (e.g., 'openai', 'anthropic', 'groq').
        model_name (str): The specific model to use from the provider.
        temperature (float): Sampling temperature for generation (0.0 to 1.0).
        max_tokens (int): Maximum number of tokens to generate.
        config (Optional[Dict]): Additional provider-specific configuration.
        optimizer (bool): Whether to use optimized model settings.
        api_key (Optional[str]): API key for the provider.
    """

    is_judge = False
    _missing_vertex_variable: str | None = None

    def __init__(
        self,
        provider: str = ModelConfigs.CLAUDE_4_5_SONNET_BEDROCK_ARN.provider,
        model_name: str = ModelConfigs.CLAUDE_4_5_SONNET_BEDROCK_ARN.model_name,
        temperature: float = ModelConfigs.CLAUDE_4_5_SONNET_BEDROCK_ARN.temperature,
        max_tokens: int = ModelConfigs.CLAUDE_4_5_SONNET_BEDROCK_ARN.max_tokens,
        config: dict[str, Any] | None = None,
        api_key: str | dict[str, Any] | None = None,
        optimizer: bool = False,
        org_id: str | None = None,
        workspace_id: str | None = None,
        model_route: Any | None = None,
        reasoning_effort: str | None = None,
        *,
        is_judge: bool = False,
        require_gateway: bool = False,
    ):
        """
        Initialize the LLM instance.

        Args:
            provider: The LLM provider to use.
            model_name: The specific model to use.
            temperature: Sampling temperature for generation.
            max_tokens: Maximum number of tokens to generate.
            config: Additional provider-specific configuration.
            api_key: API key for the provider.
            optimizer: Whether to use optimized model settings.
            org_id: Organization ID for gateway routing (X-Org-Id header).
            workspace_id: Workspace ID of the caller (identity only).
            model_route: From ``model_hub.services.model_route``. A
                ``ManagedRouteBinding`` puts the instance in managed-route
                mode: no provider key and no provider SDK or deployment
                client; each call is admitted on its own and sent once
                through the gateway managed client with the binding's
                organization/workspace and a fresh request id; no fallback
                of any kind. A BYOK ``ModelRoute`` supplies its credential
                as ``api_key``.
            is_judge: Reject an empty verdict before accounting, retry or fallback.
        """
        self.provider = provider
        self.model_name = model_name
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.reasoning_effort: str | None = parse_reasoning_effort(reasoning_effort)
        self.history: list[Message] = []
        self.config = config or {}
        self.optimizer = optimizer
        self.api_key = api_key
        self.org_id = org_id
        self.workspace_id = workspace_id
        self.model_route: Any | None = None
        if model_route is not None:
            self._bind_model_route(model_route)
            api_key = self.api_key
        self.is_judge = is_judge
        self._require_gateway = bool(require_gateway)
        self._disable_gateway_sdk_retries = False
        self.last_finish_reason: str | None = None

        # Initialize usage tracking
        self.cost: dict[str, Any] = {
            "total_cost": 0,
            "prompt_cost": 0,
            "completion_cost": 0,
        }
        self.token_usage = {
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
        # The part of token_usage already priced, and the lock that counts and
        # prices one call at a time. A judge copy (as_judge) shares both with
        # the counters, so neither prices the other's calls, and callers that
        # run a judge on several threads count and price each call once.
        self._priced_usage: dict[str, int | float] = {}
        self._usage_lock = threading.Lock()
        # Who paid, for billing: the calls recorded, and how many were sent
        # with a key the caller passed in (not one read from our environment).
        self._key_from_caller = bool(api_key)
        self._call_counts = {"calls": 0, "own_key": 0}
        if self._managed_route_active():
            # One key: managed calls take their client from the gateway port
            # per call; no provider SDK client, deployment key or retained
            # gateway client is built (a key-less deployment can run them).
            self._init_managed_route_clients()
            return
        # Initialize the appropriate client
        self._init_client(api_key)

    def _init_client(self, api_key: str | dict[str, Any] | None) -> None:
        """
        Initialize the appropriate LLM client based on the provider.

        Args:
            api_key: Optional API key to override environment variables.

        Raises:
            ValueError: If required environment variables are missing.
        """

        def _dict_api_key(cred: dict[str, Any]) -> str | None:
            raw_key = cred.get("api_key")
            if not is_filled_secret(raw_key):
                raw_key = cred.get("key")
            if (
                not isinstance(raw_key, str)
                or not is_filled_secret(raw_key)
                or is_secret_reference(raw_key)
            ):
                return None
            return raw_key.strip()

        def _dict_base_url(cred: dict[str, Any]) -> str | None:
            raw_base = cred.get("api_base")
            if not is_filled_secret(raw_base):
                raw_base = cred.get("base_url")
            if not isinstance(raw_base, str) or not raw_base.strip():
                return None
            return raw_base.strip()

        _placeholder_keys = frozenset({"api_key"})
        self._caller_supplied_api_key: str | None = None
        platform_key_conflicts: list[tuple[str, str]] = []

        def _real_caller_key(raw: Any) -> str | None:
            candidate = _dict_api_key(raw) if isinstance(raw, dict) else raw
            if not isinstance(candidate, str):
                return None
            cleaned = candidate.strip()
            if not cleaned or cleaned in _placeholder_keys:
                return None
            return cleaned

        self._caller_supplied_api_key = _real_caller_key(api_key)
        # Where the caller's key was saved for, when that is not the provider's
        # own address; the key is only ever sent there.
        self._caller_base_url = (
            _dict_base_url(api_key) if isinstance(api_key, dict) else None
        )

        def _key_for(name: str, env_var: str) -> str | None:
            # Never populate a provider slot with the platform env var when the
            # caller supplied a distinct real string key for that same provider.
            supplied = api_key if self.provider == name else None
            if isinstance(supplied, dict):
                supplied = _dict_api_key(supplied)
            elif isinstance(supplied, str):
                caller_key = _real_caller_key(supplied)
                env_value = (os.getenv(env_var) or "").strip()
                if caller_key is not None and env_value and env_value != caller_key:
                    platform_key_conflicts.append((name, env_var))
                    return None
            return optional_provider_key(supplied, env_var)

        self.provider_api_keys = {
            "groq": _key_for("groq", "GORQ_API_KEY"),
            "openai": _key_for("openai", "OPENAI_API_KEY"),
            "anthropic": _key_for("anthropic", "ANTHROPIC_API_KEY"),
            "openrouter": _key_for("openrouter", "OPENROUTER_API_KEY"),
            "xai": _key_for("xai", "XAI_API_KEY"),
            "vllm": {
                "server_url": os.getenv("VLLM_SERVER_URL", ""),
                "model_name": os.getenv("VLLM_MODEL_NAME", "vllm_model"),
            },
            "protect": {
                "toxicity": os.getenv(
                    "VLLM_PROTECT_TOXICITY_SERVER_URL",
                    "",
                ),
                "bias": os.getenv(
                    "VLLM_PROTECT_SEXISM_SERVER_URL",
                    "",
                ),
                "privacy": os.getenv(
                    "VLLM_PROTECT_PRIVACY_SERVER_URL",
                    "",
                ),
                "prompt_injection": os.getenv(
                    "VLLM_PROTECT_PROMPTINJ_SERVER_URL",
                    "",
                ),
                "api_key": os.getenv("VLLM_PROTECT_API_KEY", ""),
            },
            "protect_flash": {
                "server_url": os.getenv("VLLM_PROTECT_FLASH_SERVER_URL", ""),
                "model_name": os.getenv(
                    "VLLM_PROTECT_FLASH_MODEL_NAME", "protect_flash"
                ),
            },
            "vertex_ai": {
                "credentials_path": os.getenv("GOOGLE_APPLICATION_CREDENTIALS"),
                "project_id": os.getenv("GOOGLE_PROJECT_ID"),
            },
            "aws_bedrock_anthropic": {
                "aws_access_key": os.getenv("AWS_ACCESS_KEY_ID"),
                "aws_secret_key": os.getenv("AWS_SECRET_ACCESS_KEY"),
                "aws_region": os.getenv("AWS_BEDROCK_REGION", "us-east-1"),
            },
            "aws_bedrock": {
                "aws_access_key": os.getenv("AWS_ACCESS_KEY_ID"),
                "aws_secret_key": os.getenv("AWS_SECRET_ACCESS_KEY"),
                "aws_region": os.getenv("AWS_BEDROCK_REGION", "us-west-2"),
            },
        }

        self._platform_key_conflict: tuple[str, str] | None = (
            platform_key_conflicts[0] if platform_key_conflicts else None
        )
        self._missing_endpoint_key_error: Exception | None = None

        # Initialize provider-specific client
        if self.provider == "openai":
            if isinstance(api_key, dict):
                # Custom OpenAI-compatible credentials (saved as {"key", "api_base"}
                # or {"api_key", "api_base"/"base_url"}) must always use the
                # caller's own key and never fall back to or leak the platform
                # OPENAI_API_KEY to a custom endpoint.
                resolved_key = _dict_api_key(api_key)
                resolved_base = self._caller_base_url
                if not resolved_key:
                    raise CustomModelCredentialError(API_KEY_REQUIRED)
                client_kwargs: dict[str, Any] = {"api_key": resolved_key}
                if resolved_base is not None:
                    client_kwargs["base_url"] = resolved_base
                self.provider_api_keys["openai"] = resolved_key
                self.llm_client = OpenAI(**client_kwargs)
                self.llm_client_async = AsyncOpenAI(**client_kwargs)
            elif self._platform_key_conflict is not None:
                self.llm_client = self.llm_client_async = None  # type: ignore[assignment]
            else:
                openai_key = self.provider_api_keys.get("openai")
                if isinstance(openai_key, str) and openai_key:
                    self.llm_client = OpenAI(api_key=openai_key)
                    self.llm_client_async = AsyncOpenAI(api_key=openai_key)
                else:
                    # Leave direct SDK clients unset when no OpenAI key is configured;
                    # internal gateway routing still works without a direct vendor key.
                    self.llm_client = self.llm_client_async = None  # type: ignore[assignment]
        elif self.provider == "anthropic":
            if isinstance(api_key, dict):
                anthropic_key: str | None = _dict_api_key(api_key)
                if not anthropic_key:
                    raise CustomModelCredentialError(API_KEY_REQUIRED)
                self.provider_api_keys["anthropic"] = anthropic_key
            elif self._platform_key_conflict is not None:
                anthropic_key = None
            else:
                raw_anthropic_key = self.provider_api_keys.get("anthropic")
                anthropic_key = (
                    raw_anthropic_key if isinstance(raw_anthropic_key, str) else None
                )
            if self._platform_key_conflict is not None:
                self.llm_client = self.llm_client_async = None  # type: ignore[assignment]
            else:
                anthropic_kwargs: dict[str, Any] = {"api_key": anthropic_key}
                if self._caller_base_url is not None:
                    anthropic_kwargs["base_url"] = self._caller_base_url
                self.llm_client = anthropic.Client(**anthropic_kwargs)  # type: ignore[assignment]  # llm_client holds the configured provider's SDK client
                self.llm_client_async = AsyncAnthropic(**anthropic_kwargs)
        elif self.provider == "openrouter":
            # Left as None, not an SDK client, when no OpenRouter key is set,
            # gateway-only routing is required, or a caller key conflicts with
            # the platform env variable. If no gateway client is available
            # either, the deferred ProviderKeyMissingError is raised below.
            self.llm_client = self.llm_client_async = None  # type: ignore[assignment]
            openrouter_key: str | None = None
            if (
                not getattr(self, "_require_gateway", False)
                and self._platform_key_conflict is None
            ):
                try:
                    openrouter_key = self._endpoint_key(api_key, "OPENROUTER_API_KEY")
                except ProviderKeyMissingError as exc:
                    self._missing_endpoint_key_error = exc
            if openrouter_key is not None:
                self.provider_api_keys["openrouter"] = openrouter_key
                if self.api_key is None:
                    self.api_key = openrouter_key
                self.llm_client = OpenAI(
                    base_url="https://openrouter.ai/api/v1",
                    api_key=openrouter_key,
                )
                self.llm_client_async = AsyncOpenAI(
                    base_url="https://openrouter.ai/api/v1",
                    api_key=openrouter_key,
                )
        elif self.provider == "xai":
            # Left as None, not an SDK client, when no xAI key is set,
            # gateway-only routing is required, or a caller key conflicts with
            # the platform env variable; direct requests check for it with
            # _require_direct_client, and missing keys without a gateway raise below.
            self.llm_client = self.llm_client_async = None  # type: ignore[assignment]
            xai_key: str | None = None
            if (
                not getattr(self, "_require_gateway", False)
                and self._platform_key_conflict is None
            ):
                try:
                    xai_key = self._endpoint_key(api_key, "XAI_API_KEY")
                except ProviderKeyMissingError as exc:
                    self._missing_endpoint_key_error = exc
            if xai_key is not None:
                self.provider_api_keys["xai"] = xai_key
                if self.api_key is None:
                    self.api_key = xai_key
                self.llm_client = OpenAI(
                    base_url="https://api.x.ai/v1",
                    api_key=xai_key,
                )
                self.llm_client_async = AsyncOpenAI(
                    base_url="https://api.x.ai/v1",
                    api_key=xai_key,
                )
        elif self.provider == "vllm":
            vllm_config = self.provider_api_keys.get("vllm", {})
            if isinstance(vllm_config, dict):
                self.server_url = vllm_config.get("server_url", "")
                self.vllm_model = vllm_config.get("model_name", "")
        elif self.provider == "protect":
            protect_config = self.provider_api_keys.get("protect", {})
            if isinstance(protect_config, dict):
                self.protect_api_key = str(protect_config.get("api_key") or "")
                self.protect_urls = {
                    k: v for k, v in protect_config.items() if k != "api_key"
                }
            else:
                self.protect_api_key = ""
                self.protect_urls = {}
        elif self.provider == "protect_flash":
            protect_flash_config = self.provider_api_keys.get("protect_flash", {})
            if isinstance(protect_flash_config, dict):
                self.server_url = protect_flash_config.get("server_url", "")
                self.vllm_model = protect_flash_config.get("model_name", "")
        elif self.provider == "aws_bedrock_anthropic":
            aws_creds = self.provider_api_keys.get("aws_bedrock_anthropic", {})
            if isinstance(aws_creds, dict):
                self.llm_client = AnthropicBedrock(  # type: ignore
                    aws_access_key=aws_creds.get("aws_access_key"),
                    aws_secret_key=aws_creds.get("aws_secret_key"),
                    aws_region=aws_creds.get("aws_region"),
                )
                self.llm_client_async = AsyncAnthropicBedrock(  # type: ignore
                    aws_access_key=aws_creds.get("aws_access_key"),
                    aws_secret_key=aws_creds.get("aws_secret_key"),
                    aws_region=aws_creds.get("aws_region"),
                )
        elif self.provider == "aws_bedrock":
            aws_creds = self.provider_api_keys.get("aws_bedrock", {})
            if isinstance(aws_creds, dict):
                session = boto3.Session(
                    aws_access_key_id=aws_creds.get("aws_access_key"),
                    aws_secret_access_key=aws_creds.get("aws_secret_key"),
                    region_name=aws_creds.get("aws_region"),
                )
                self.client = session.client("bedrock-runtime")
        elif self.provider == "vertex_ai":
            self._missing_vertex_variable = next(
                (name for name in VERTEX_ENV_VARIABLES if not os.getenv(name)), None
            )
            self._vertex_client_init_error: Exception | None = None
            if self._missing_vertex_variable is not None:
                # No direct client. A gateway can still serve the calls; with
                # no gateway either, this is refused below.
                self.llm_client = None  # type: ignore[assignment]
                self.llm_client_async = None  # type: ignore[assignment]
            else:
                vertex_location = (
                    ModelConfigs.get_vertex_location(self.model_name)
                    or os.getenv("GOOGLE_CLOUD_LOCATION")
                    or "global"
                )
                try:
                    self.llm_client = genai.Client(
                        vertexai=True,
                        project=os.getenv("GOOGLE_CLOUD_PROJECT"),
                        location=vertex_location,
                        http_options=HttpOptions(api_version="v1"),
                    )  # type: ignore[assignment]
                    self.llm_client_async = genai.Client(
                        vertexai=True,
                        project=os.getenv("GOOGLE_CLOUD_PROJECT"),
                        location=vertex_location,
                        http_options=HttpOptions(api_version="v1"),
                    )  # type: ignore[assignment]
                except Exception as exc:  # noqa: BLE001 - invalid/placeholder local Vertex credentials must not block gateway-backed init
                    self._vertex_client_init_error = exc
                    self.llm_client = None  # type: ignore[assignment]
                    self.llm_client_async = None  # type: ignore[assignment]

        # Initialize gateway client for internal LLM routing (all providers)
        self._gateway_client = None
        try:
            from ee.usage.services.gateway_llm_client import get_gateway_client

            self._gateway_client = get_gateway_client()
        except ImportError:
            if self._requires_managed_transport():
                raise
        except Exception:
            if self._requires_managed_transport():
                raise

        # Initialize async gateway client for non-blocking LLM routing
        self._async_gateway_client = None
        try:
            from ee.usage.services.gateway_llm_client import get_async_gateway_client

            self._async_gateway_client = get_async_gateway_client()
        except ImportError:
            if self._requires_managed_transport():
                raise
        except Exception:
            if self._requires_managed_transport():
                raise

        if self._gateway_client is None and self._async_gateway_client is None:
            self._require_vertex_credentials()
            vertex_init_err = getattr(self, "_vertex_client_init_error", None)
            if vertex_init_err is not None:
                raise vertex_init_err
            endpoint_key_err = getattr(self, "_missing_endpoint_key_error", None)
            if endpoint_key_err is not None:
                raise endpoint_key_err

    def _require_vertex_credentials(self) -> None:
        """Raise when a direct Vertex AI request has no deployment credentials.

        ``_missing_vertex_variable`` is set only on a ``vertex_ai`` instance
        built without them, which can send its calls through the gateway only.
        """
        if self._missing_vertex_variable is not None:
            raise VertexCredentialsMissingError(
                f"{self._missing_vertex_variable} environment variable must be set"
            )

    def _given_key_arguments(self) -> dict[str, Any]:
        """Return LiteLLM credential kwargs when an explicit BYOK ``api_key`` was passed."""
        raw_key = getattr(self, "api_key", None)
        if not raw_key:
            return {}
        if isinstance(raw_key, str):
            cleaned = raw_key.strip()
            return {"api_key": cleaned} if is_filled_secret(cleaned) else {}
        if isinstance(raw_key, dict):
            key_fields = api_key_kwargs(raw_key)
            if not is_filled_secret(key_fields.get("api_base")):
                key_fields.pop("api_base", None)
                caller_base = getattr(self, "_caller_base_url", None)
                if not is_filled_secret(caller_base):
                    raw_base = raw_key.get("base_url")
                    caller_base = (
                        raw_base.strip()
                        if isinstance(raw_base, str) and is_filled_secret(raw_base)
                        else None
                    )
                if is_filled_secret(caller_base):
                    key_fields["api_base"] = caller_base
            return {k: v for k, v in key_fields.items() if v}
        return {}

    def _endpoint_key(self, api_key: Any, env_var: str) -> str | None:
        """Key for an OpenAI-compatible client on ``self.provider``'s endpoint.

        A string key from the caller wins, then ``env_var``, then the
        organization's AI Gateway BYOK / model-hub key when ``self.org_id`` is
        set. A dict credential (a custom model's JSON, sent through litellm
        with its own api_base) is never used for this endpoint: with no env or
        BYOK key, ``None`` is returned and no direct client is built. Any other
        missing key raises ``ProviderKeyMissingError`` (a ``ValueError``).
        """
        if isinstance(api_key, dict):
            return optional_provider_key(
                None,
                env_var,
                provider=self.provider,
                organization_id=getattr(self, "org_id", None),
                workspace_id=getattr(self, "workspace_id", None),
            )
        return required_provider_key(
            self.provider,
            api_key,
            env_var,
            organization_id=getattr(self, "org_id", None),
            workspace_id=getattr(self, "workspace_id", None),
        )

    def _require_direct_client(self, attr: str) -> None:
        """Raise before a direct-client request when no client was built."""
        conflict = getattr(self, "_platform_key_conflict", None)
        if conflict is not None:
            provider_name, env_var = conflict
            raise ValueError(
                f"Refusing to use platform {env_var} for provider '{provider_name}' "
                "when a caller-supplied API key is present."
            )
        if getattr(self, attr, None) is None:
            raise ValueError(
                f"No API key configured for provider '{self.provider}'; "
                "cannot call its endpoint directly."
            )

    GATEWAY_MAX_ATTEMPTS = 3
    GATEWAY_RETRY_BACKOFF = (0.5, 1.0, 2.0)

    def _requires_managed_transport(self, model: object | None = None) -> bool:
        try:
            from ee.licensing.managed_ai import is_managed_model
            from ee.usage.deployment import DeploymentMode
        except ImportError:
            return False
        return DeploymentMode.is_ee() and is_managed_model(model or self.model_name)

    # One key: managed-route mode (model_hub.services.model_route). A managed
    # binding carries no provider key. Each call is admitted on its own and
    # sent once through the gateway managed client with the binding's
    # organization and workspace and its own request id
    # (managed_chat_completion); a refusal or failure is final: no retry on
    # litellm, on the deployment's keys or on a fallback model.

    def _init_managed_route_clients(self) -> None:
        self.provider_api_keys = {}
        self.llm_client = None  # type: ignore[assignment]
        self.llm_client_async = None  # type: ignore[assignment]
        self._gateway_client = None
        self._async_gateway_client = None

    def _bind_model_route(self, route: Any) -> None:
        mode = getattr(route, "mode", None)
        if mode == "byok":
            if self.api_key is None:
                self.api_key = route.credential
            return
        if mode != "managed":
            raise ValueError("Unknown model route mode")
        from model_hub.services.model_route import is_managed_route_binding

        if not is_managed_route_binding(route):
            # An admitted route is one request; an LLM makes many calls,
            # each admitted on its own from the binding.
            raise ValueError("A managed model route must be a ManagedRouteBinding")
        if self.api_key:
            raise ValueError("A managed model route carries no provider key")
        route_org = getattr(route, "organization_id", None)
        if not route_org:
            raise ValueError("A managed model route needs an organization")
        if self.org_id and str(self.org_id) != str(route_org):
            raise ValueError("The model route belongs to another organization")
        route_workspace = getattr(route, "workspace_id", None)
        if (
            self.workspace_id
            and route_workspace
            and str(self.workspace_id) != str(route_workspace)
        ):
            raise ValueError("The model route belongs to another workspace")
        self.org_id = str(route_org)
        self.workspace_id = route_workspace
        self.model_route = route

    def _managed_route_active(self) -> bool:
        return getattr(self, "model_route", None) is not None

    def _managed_route_request(
        self, payload: dict, tools: list | None = None
    ) -> dict[str, Any]:
        """Gateway arguments for one managed call. The adapter refuses a
        model other than the binding's (an override or a fallback) before
        anything is admitted, and sets the identity headers for each
        admitted request. The full response is returned, never a stream."""
        kwargs = self._build_gateway_request_kwargs(payload=payload, extra_headers=None)
        for name in ("extra_headers", "stream", "stream_options"):
            kwargs.pop(name, None)
        if tools:
            kwargs["tools"] = tools
        return kwargs

    def _managed_route_completion(
        self,
        payload: dict,
        tools: list | None = None,
        deadline_monotonic: float | None = None,
    ) -> Any:
        """One admitted gateway call (its own admission and request id), or
        a typed refusal; never None and never another transport."""
        from model_hub.services.model_route import managed_chat_completion

        return managed_chat_completion(
            self.model_route,
            self._managed_route_request(payload, tools),
            deadline_monotonic=deadline_monotonic,
        )

    async def _managed_route_completion_async(
        self, payload: dict, tools: list | None = None
    ) -> Any:
        """The async one admitted gateway call; admission, access check and
        client lookup run off the event loop."""
        from model_hub.services.model_route import managed_chat_completion_async

        return await managed_chat_completion_async(
            self.model_route, self._managed_route_request(payload, tools)
        )

    def _managed_route_content(self, response: Any) -> str:
        self._set_last_finish_reason_from_response(response)
        self._record_call(response)
        content = response.choices[0].message.content
        return content if content is not None else ""

    def _refuse_fallback_on_managed_route(self) -> None:
        """No fallback model or provider ever runs for a managed route."""
        if self._managed_route_active():
            from model_hub.services.model_route import ManagedRouteCallFailed

            raise ManagedRouteCallFailed()

    def _resolve_org_byok_gateway_headers(self) -> dict[str, str] | None:
        """Build headers for routing an org BYOK call through the AI Gateway.

        Covers both key stores:
        * AI Gateway > Providers BYOK rows (routed natively via org provider config)
        * Settings > AI Providers keys (passed per-request via X-Agentcc-Provider-Key
          over the internal gateway URL using the org-bound platform key)
        """
        org_id = getattr(self, "org_id", None)
        if not org_id:
            return None
        from agentcc.services.platform_key import (
            build_platform_gateway_headers,
            byok_gateway_routing_enabled,
            extract_plain_provider_key,
        )

        if not byok_gateway_routing_enabled():
            return None

        plain_key = extract_plain_provider_key(getattr(self, "api_key", None))
        has_gw_byok = False
        gw_plain_key: str | None = None
        provider = getattr(self, "provider", None)
        if provider:
            try:
                from django.core.exceptions import ImproperlyConfigured
                from django.db import DatabaseError

                from model_hub.services.gateway_provider_keys import (
                    lookup_gateway_provider_credential,
                    split_custom_endpoint,
                )
            except ImportError:
                has_gw_byok = False
            else:
                try:
                    gw_plain_key, gw_cfg = lookup_gateway_provider_credential(
                        org_id,
                        provider,
                        workspace_id=getattr(self, "workspace_id", None),
                    )
                    has_gw_byok = bool(gw_plain_key or gw_cfg)
                    if gw_cfg and not gw_plain_key:
                        # Saved for a custom base URL: still the key to compare.
                        gw_plain_key = split_custom_endpoint(gw_cfg)[0]
                        if not isinstance(gw_plain_key, str):
                            gw_plain_key = None
                except (
                    ImproperlyConfigured,
                    DatabaseError,
                    LookupError,
                    ValueError,
                    TypeError,
                    RuntimeError,
                    OSError,
                ):
                    has_gw_byok = False

        if not has_gw_byok and not plain_key:
            return None

        # Send the per-request provider key header when using a Settings/direct key
        # (not already backed by an identical Gateway BYOK provider row).
        header_provider_key: str | None = None
        if plain_key and (
            not has_gw_byok or (gw_plain_key and plain_key != gw_plain_key)
        ):
            header_provider_key = plain_key

        cfg = self.config if isinstance(getattr(self, "config", None), dict) else {}
        source = str(
            cfg.get("source")
            or ("eval_judge" if getattr(self, "is_judge", False) else "platform_llm")
        )
        return build_platform_gateway_headers(
            organization_id=org_id,
            source=source,
            workspace_id=getattr(self, "workspace_id", None),
            run_type=cfg.get("run_type"),
            template_id=cfg.get("template_id"),
            dataset_id=cfg.get("dataset_id"),
            run_id=cfg.get("run_id") or cfg.get("experiment_id"),
            provider_api_key=header_provider_key,
            provider=provider,
        )

    def _try_org_byok_gateway_completion(
        self,
        payload: dict,
        tools: list | None = None,
        deadline_monotonic: float | None = None,
    ) -> Any | None:
        """Route a BYOK LLM call through the org's AI Gateway with its platform key."""
        org_id = getattr(self, "org_id", None)
        if not org_id:
            return None
        extra_headers = self._resolve_org_byok_gateway_headers()
        if extra_headers is None:
            return None
        from agentcc.services.platform_key import (
            get_org_gateway_client,
            is_gateway_policy_refusal,
        )

        client_pair = get_org_gateway_client(org_id, async_client=False)
        if client_pair is None:
            return None
        gateway_client, _ = client_pair

        kwargs = self._build_gateway_request_kwargs(
            payload=payload,
            extra_headers=extra_headers,
        )
        if tools:
            kwargs["tools"] = tools
        if deadline_monotonic is not None:
            remaining = deadline_monotonic - time.monotonic()
            if remaining <= 0:
                raise GatewayDeadlineExceeded("gateway completion deadline exceeded")
            kwargs["timeout"] = remaining

        try:
            return gateway_client.chat.completions.create(**kwargs)
        except Exception as gw_err:
            if is_gateway_policy_refusal(gw_err):
                raise
            logger.warning(
                "org_byok_gateway_fallback",
                error_type=type(gw_err).__name__,
                model=payload.get("model", self.model_name),
                organization_id=str(org_id),
            )
            return None

    async def _try_org_byok_gateway_completion_async(
        self,
        payload: dict,
        tools: list | None = None,
    ) -> Any | None:
        """Async twin of ``_try_org_byok_gateway_completion``."""
        org_id = getattr(self, "org_id", None)
        if not org_id:
            return None
        from asgiref.sync import sync_to_async

        extra_headers = await sync_to_async(
            self._resolve_org_byok_gateway_headers, thread_sensitive=True
        )()
        if extra_headers is None:
            return None
        from agentcc.services.platform_key import (
            get_org_gateway_client,
            is_gateway_policy_refusal,
        )

        client_pair = await sync_to_async(
            get_org_gateway_client, thread_sensitive=True
        )(org_id, async_client=True)
        if client_pair is None:
            return None
        gateway_client, _ = client_pair

        kwargs = self._build_gateway_request_kwargs(
            payload=payload,
            extra_headers=extra_headers,
        )
        if tools:
            kwargs["tools"] = tools

        try:
            return await gateway_client.chat.completions.create(**kwargs)
        except Exception as gw_err:
            if is_gateway_policy_refusal(gw_err):
                raise
            logger.warning(
                "org_byok_async_gateway_fallback",
                error_type=type(gw_err).__name__,
                model=payload.get("model", self.model_name),
                organization_id=str(org_id),
            )
            return None

    def _uses_caller_api_key(self) -> bool:
        """True when an explicit caller/org BYOK credential is set (not a deployment env var)."""
        if getattr(self, "_caller_supplied_api_key", None) is not None:
            return True
        raw_key = getattr(self, "api_key", None)
        if isinstance(raw_key, dict):
            return True
        if not hasattr(self, "_caller_supplied_api_key") or getattr(
            self, "org_id", None
        ):
            return bool(raw_key)
        return False

    @staticmethod
    def _is_cloud_deployment() -> bool:
        try:
            from ee.usage.deployment import DeploymentMode

            return bool(DeploymentMode.is_cloud())
        except (ImportError, AttributeError, RuntimeError):
            return False

    def _should_fail_closed_on_cloud_gateway(
        self,
        *,
        direct_job=None,
        streaming: bool = False,
        ws_manager=None,
    ) -> bool:
        """True when a Cloud internal gateway call must fail closed instead of
        escaping to local direct provider credentials or fallback models."""
        if not self._is_cloud_deployment() or self._uses_caller_api_key():
            return False
        if getattr(self, "_require_gateway", False):
            return True
        return bool(
            getattr(self, "_async_gateway_client", None) is not None
            and (direct_job is not None or (streaming and ws_manager))
        )

    @staticmethod
    def _no_retry_gateway_client(client: Any, *, disable_retries: bool) -> Any:
        """Disable hidden OpenAI SDK retries for metered prompt calls."""
        if disable_retries and callable(getattr(client, "with_options", None)):
            return client.with_options(max_retries=0)
        return client

    def _gateway_request_headers(self, *, disable_fallback: bool) -> dict[str, str]:
        headers: dict[str, str] = {}
        org_id = getattr(self, "org_id", None)
        if isinstance(org_id, str) and org_id:
            headers["X-Org-Id"] = org_id
        if disable_fallback:
            headers["x-agentcc-config"] = '{"fallback":{"enabled":false}}'
        return headers

    @staticmethod
    def _gateway_header_substitution_error(
        headers: Any, *, requested_model: str
    ) -> str | None:
        if headers is None:
            return None
        if str(headers.get("x-agentcc-fallback-used") or "").strip().lower() == "true":
            return "Internal AI Gateway substituted a fallback model"
        header_model = str(headers.get("x-agentcc-model-used") or "").strip()
        if header_model and not direct_metering.models_match(
            requested_model, header_model
        ):
            return (
                f"Internal AI Gateway substituted model {header_model!r} "
                f"for requested {requested_model!r}"
            )
        return None

    @staticmethod
    def _validate_gateway_served_model(
        response: Any,
        *,
        requested_model: str,
        reject_fallback: bool,
        is_stream: bool = False,
    ) -> None:
        if not reject_fallback or response is None or is_stream:
            return
        served = getattr(response, "model", None)
        if isinstance(served, str) and served.strip():
            if not direct_metering.models_match(requested_model, served):
                raise ValueError(
                    f"Internal AI Gateway substituted model {served!r} "
                    f"for requested {requested_model!r}"
                )

    @classmethod
    def _gateway_create_sync(
        cls,
        client: Any,
        kwargs: dict[str, Any],
        *,
        requested_model: str,
        reject_fallback: bool,
    ) -> Any:
        if reject_fallback and isinstance(client, OpenAI):
            raw_resp = client.chat.completions.with_raw_response.create(**kwargs)
            header_err = cls._gateway_header_substitution_error(
                raw_resp.headers, requested_model=requested_model
            )
            if header_err is not None:
                try:
                    raw_resp.http_response.close()
                except (OSError, RuntimeError):
                    logger.debug("gateway_response_close_failed", exc_info=True)
                raise ValueError(header_err)
            response = raw_resp.parse()
        else:
            response = client.chat.completions.create(**kwargs)
        cls._validate_gateway_served_model(
            response,
            requested_model=requested_model,
            reject_fallback=reject_fallback,
            is_stream=bool(kwargs.get("stream")),
        )
        return response

    @classmethod
    async def _gateway_create_async(
        cls,
        client: Any,
        kwargs: dict[str, Any],
        *,
        requested_model: str,
        reject_fallback: bool,
    ) -> Any:
        if reject_fallback and isinstance(client, AsyncOpenAI):
            raw_resp = await client.chat.completions.with_raw_response.create(**kwargs)
            header_err = cls._gateway_header_substitution_error(
                raw_resp.headers, requested_model=requested_model
            )
            if header_err is not None:
                try:
                    await raw_resp.http_response.aclose()
                except (OSError, RuntimeError):
                    logger.debug("gateway_response_close_failed", exc_info=True)
                raise ValueError(header_err)
            response = raw_resp.parse()
        else:
            response = await client.chat.completions.create(**kwargs)
        cls._validate_gateway_served_model(
            response,
            requested_model=requested_model,
            reject_fallback=reject_fallback,
            is_stream=bool(kwargs.get("stream")),
        )
        return response

    def _try_gateway_completion(
        self,
        payload: dict,
        tools: list | None = None,
        deadline_monotonic: float | None = None,
        raise_on_transport_failure: bool = False,
    ) -> Any | None:
        """Attempt completion via the Agentcc gateway. Returns response or None on failure.

        With ``raise_on_transport_failure``, a run whose every attempt failed
        in transport (connection, timeout, gateway 5xx) raises
        ``GatewayTransportError`` instead of returning None, and a 404 raises
        ``GatewayModelUnknownError`` at once. A refusal by the
        organization's provider lock or data policy is raised. Any other
        failure, a missing client and a skipped gateway still return None."""
        if self._managed_route_active():
            # Managed route: the response, or a refusal; never None.
            return self._managed_route_completion(
                payload, tools=tools, deadline_monotonic=deadline_monotonic
            )
        model = payload.get("model") or self.model_name
        is_protect = str(model).startswith("protect")
        if self._requires_managed_transport(model):
            # Only Protect opts into bounded managed requests here. Preserve
            # the existing refusal for bounded tool completions.
            if deadline_monotonic is not None and (tools is not None or not is_protect):
                raise TimeoutError(
                    "bounded tool completion is unavailable for managed transport"
                )
        if isinstance(payload, dict) and "messages" in payload:
            from agentic_eval.core.llm.judge_text_sanitizer import (
                sanitize_judge_messages,
            )

            payload = {
                **payload,
                "messages": sanitize_judge_messages(payload["messages"]),
            }
        if self._requires_managed_transport(model):
            try:
                return self._try_managed_ai_completion(
                    payload, tools=tools, deadline_monotonic=deadline_monotonic
                )
            except GatewayDeadlineExceeded:
                raise
            except Exception as exc:
                failure = _managed_failure(exc) if raise_on_transport_failure else None
                if failure is None:
                    raise
                raise failure from exc

        if self._uses_caller_api_key():
            return self._try_org_byok_gateway_completion(
                payload, tools=tools, deadline_monotonic=deadline_monotonic
            )
        base_gateway_client = getattr(self, "_gateway_client", None)
        if base_gateway_client is None:
            if self._should_fail_closed_on_cloud_gateway():
                raise RuntimeError(
                    "Internal AI Gateway client is unavailable on Cloud deployment"
                )
            return None

        disable_retries = getattr(self, "_require_gateway", False) or getattr(
            self, "_disable_gateway_sdk_retries", False
        )
        extra_headers = self._gateway_request_headers(disable_fallback=disable_retries)
        kwargs = self._build_gateway_request_kwargs(
            payload=payload,
            extra_headers=extra_headers or None,
        )
        if tools:
            kwargs["tools"] = tools

        from agentcc.services.platform_key import is_gateway_policy_refusal

        requested_model = str(kwargs.get("model") or self.model_name)
        max_attempts = 1 if disable_retries else self.GATEWAY_MAX_ATTEMPTS
        last_error: BaseException | None = None
        all_transport = True
        for attempt in range(max_attempts):
            gateway_client = base_gateway_client
            if deadline_monotonic is not None:
                remaining = deadline_monotonic - time.monotonic()
                if remaining <= 0:
                    # Chain the previous attempt's error, if any, so the
                    # cause survives a backoff that used up the budget.
                    raise GatewayDeadlineExceeded(
                        "gateway completion deadline exceeded"
                    ) from last_error
                # The SDK timeout bounds network inactivity. Give the gateway
                # the remaining budget too, so it can cancel upstream work.
                if is_protect:
                    kwargs["extra_headers"] = {
                        **extra_headers,
                        "x-agentcc-request-timeout": str(max(1, int(remaining * 1000))),
                    }
                if callable(getattr(gateway_client, "with_options", None)):
                    gateway_client = gateway_client.with_options(
                        timeout=remaining,
                        max_retries=0,
                    )
                else:
                    kwargs["timeout"] = remaining
            else:
                gateway_client = self._no_retry_gateway_client(
                    gateway_client, disable_retries=disable_retries
                )
            try:
                response = self._gateway_create_sync(
                    gateway_client,
                    kwargs,
                    requested_model=requested_model,
                    reject_fallback=disable_retries,
                )
            except Exception as gw_err:
                if isinstance(
                    gw_err, ProviderRequestRefusalError
                ) or is_gateway_policy_refusal(gw_err):
                    raise
                last_error = gw_err
                if not _is_gateway_transport_error(gw_err):
                    all_transport = False
                logger.warning(
                    "gateway_attempt_failed",
                    error=str(gw_err),
                    model=payload.get("model", self.model_name),
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                )
                if (
                    raise_on_transport_failure
                    and isinstance(gw_err, APIStatusError)
                    and gw_err.status_code == 404
                ):
                    raise GatewayModelUnknownError(
                        "gateway has no model of this name"
                    ) from gw_err
                if deadline_monotonic is not None:
                    # Checked on every attempt, the last included: a bounded
                    # caller whose wall has passed gets a typed timeout, not
                    # the "gateway unavailable" None that invites a fallback.
                    remaining = deadline_monotonic - time.monotonic()
                    if remaining <= 0 or (is_protect and _is_gateway_timeout(gw_err)):
                        raise GatewayDeadlineExceeded(
                            "gateway completion timed out"
                        ) from gw_err
                if attempt < max_attempts - 1:
                    delay = self.GATEWAY_RETRY_BACKOFF[attempt]
                    if deadline_monotonic is not None:
                        delay = min(delay, remaining)
                    time.sleep(delay)
            else:
                if (
                    deadline_monotonic is not None
                    and time.monotonic() >= deadline_monotonic
                ):
                    raise GatewayDeadlineExceeded(
                        "gateway completion deadline exceeded"
                    )
                if response is None and self._should_fail_closed_on_cloud_gateway():
                    raise ValueError("Internal AI Gateway returned an empty response")
                return response
        if raise_on_transport_failure and last_error is not None and all_transport:
            raise GatewayTransportError(
                f"gateway transport failed after {max_attempts} attempts"
            ) from last_error
        if self._should_fail_closed_on_cloud_gateway() and last_error is not None:
            self._raise_if_non_retryable_client_error(last_error)
            raise last_error
        return None

    def _try_managed_ai_completion(
        self,
        payload: dict,
        tools: list | None = None,
        deadline_monotonic: float | None = None,
    ) -> Any:
        model = payload.get("model", self.model_name)
        if not self._requires_managed_transport(model):
            return None
        from ee.licensing.managed_ai import chat_completion

        managed_payload = dict(payload)
        if tools:
            managed_payload["tools"] = tools
        if deadline_monotonic is None:
            response = chat_completion(managed_payload)
        else:
            from ee.licensing.activation_client import ManagedServiceError

            remaining = deadline_monotonic - time.monotonic()
            if remaining <= 0:
                raise GatewayDeadlineExceeded("gateway completion deadline exceeded")
            try:
                # The remaining budget is the transport timeout too: without it
                # the managed call's own default would cap a longer deadline.
                response = chat_completion(
                    managed_payload,
                    timeout=remaining,
                    deadline_monotonic=deadline_monotonic,
                )
            except ManagedServiceError as exc:
                if (
                    exc.code == "GATEWAY_TIMEOUT"
                    or time.monotonic() >= deadline_monotonic
                ):
                    raise GatewayDeadlineExceeded(
                        "gateway completion timed out"
                    ) from exc
                raise
            if time.monotonic() >= deadline_monotonic:
                raise GatewayDeadlineExceeded("gateway completion deadline exceeded")
        return self._to_openai_like_response(response)

    def _to_openai_like_response(self, value: Any) -> Any:
        if isinstance(value, dict):
            return SimpleNamespace(
                **{
                    key: self._to_openai_like_response(val)
                    for key, val in value.items()
                }
            )
        if isinstance(value, list):
            return [self._to_openai_like_response(item) for item in value]
        return value

    def _build_gateway_request_kwargs(
        self,
        payload: dict,
        extra_headers: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        kwargs = {
            "model": payload.get("model", self.model_name),
            "messages": payload["messages"],
            "temperature": payload.get("temperature", self.temperature),
            "max_tokens": payload.get("max_tokens", self.max_tokens),
            "extra_headers": extra_headers,
        }

        for field in ("response_format", "stream", "stream_options", "tool_choice"):
            if field in payload:
                kwargs[field] = payload[field]

        return kwargs

    async def _try_gateway_completion_async(
        self, payload: dict, tools: list | None = None, direct_job=None
    ) -> Any | None:
        """Async version: attempt completion via Agentcc gateway."""
        if self._managed_route_active():
            if direct_job is not None:
                return await direct_metering.dispatch(
                    direct_job,
                    payload,
                    self._managed_route_completion_async,
                    payload,
                    tools=tools,
                )
            return await self._managed_route_completion_async(payload, tools=tools)
        if isinstance(payload, dict) and "messages" in payload:
            from agentic_eval.core.llm.judge_text_sanitizer import (
                sanitize_judge_messages,
            )

            payload = {
                **payload,
                "messages": sanitize_judge_messages(payload["messages"]),
            }
        if direct_job is not None and self._requires_managed_transport(
            payload.get("model")
        ):
            return await direct_metering.dispatch(
                direct_job,
                payload,
                self._try_managed_ai_completion_async,
                payload,
                tools=tools,
            )
        managed_response = await self._try_managed_ai_completion_async(
            payload, tools=tools
        )
        if managed_response is not None:
            return managed_response

        if self._uses_caller_api_key():
            return await self._try_org_byok_gateway_completion_async(
                payload, tools=tools
            )
        gateway_client = getattr(self, "_async_gateway_client", None)
        if gateway_client is None:
            if self._should_fail_closed_on_cloud_gateway(direct_job=direct_job):
                raise RuntimeError(
                    "Internal AI Gateway client is unavailable on Cloud deployment"
                )
            return None

        disable_retries = (
            direct_job is not None
            or getattr(self, "_require_gateway", False)
            or getattr(self, "_disable_gateway_sdk_retries", False)
        )
        extra_headers = self._gateway_request_headers(disable_fallback=disable_retries)
        kwargs = self._build_gateway_request_kwargs(
            payload=payload,
            extra_headers=extra_headers or None,
        )
        if tools:
            kwargs["tools"] = tools

        from agentcc.services.platform_key import is_gateway_policy_refusal

        requested_model = str(kwargs.get("model") or self.model_name)
        call_client = self._no_retry_gateway_client(
            gateway_client, disable_retries=disable_retries
        )

        async def _call_gateway(**call_kwargs: Any) -> Any:
            return await self._gateway_create_async(
                call_client,
                call_kwargs,
                requested_model=requested_model,
                reject_fallback=disable_retries,
            )

        max_attempts = 1 if disable_retries else self.GATEWAY_MAX_ATTEMPTS
        last_gw_err: Exception | None = None
        for attempt in range(max_attempts):
            try:
                response = await direct_metering.dispatch(
                    direct_job,
                    kwargs,
                    _call_gateway,
                    **kwargs,
                )
                if response is None and self._should_fail_closed_on_cloud_gateway(
                    direct_job=direct_job
                ):
                    raise ValueError("Internal AI Gateway returned an empty response")
                return response
            except Exception as gw_err:
                last_gw_err = gw_err
                if isinstance(
                    gw_err, ProviderRequestRefusalError
                ) or is_gateway_policy_refusal(gw_err):
                    raise
                if direct_metering.has_unresolved_call(direct_job):
                    raise
                logger.warning(
                    "async_gateway_attempt_failed",
                    error=gw_err.__class__.__name__
                    if direct_job is not None
                    else str(gw_err),
                    model=payload.get("model", self.model_name),
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                )
                if attempt < max_attempts - 1:
                    await asyncio.sleep(self.GATEWAY_RETRY_BACKOFF[attempt])
        if (
            self._should_fail_closed_on_cloud_gateway(direct_job=direct_job)
            and last_gw_err is not None
        ):
            self._raise_if_non_retryable_client_error(last_gw_err)
            raise last_gw_err
        return None

    async def _try_gateway_stream_async(
        self,
        payload: dict,
        *,
        direct_job=None,
        ws_manager=None,
        current_activity: str | None = None,
        on_stream_start=None,
    ) -> Any | None:
        """Stream an internal platform completion through the AgentCC gateway.

        Returns the final streamed text when ``direct_job`` is active (after
        ``direct_metering.consume_stream`` has emitted all WebSocket frames and
        recorded exact usage), the open async stream when ``direct_job`` is
        ``None``, or ``None`` if the gateway cannot open the stream on a
        non-Cloud deployment that may fall back to direct provider streaming.
        """
        if self._uses_caller_api_key():
            return None
        gateway_client = getattr(self, "_async_gateway_client", None)
        if gateway_client is None:
            if self._should_fail_closed_on_cloud_gateway(
                direct_job=direct_job, streaming=True, ws_manager=ws_manager
            ):
                raise RuntimeError(
                    "Internal AI Gateway client is unavailable on Cloud deployment"
                )
            return None

        stream_payload = dict(payload)
        if "messages" in stream_payload:
            from agentic_eval.core.llm.judge_text_sanitizer import (
                sanitize_judge_messages,
            )

            stream_payload["messages"] = sanitize_judge_messages(
                stream_payload["messages"]
            )
        stream_payload["stream"] = True
        stream_payload["stream_options"] = {"include_usage": True}

        extra_headers = self._gateway_request_headers(disable_fallback=True)
        kwargs = self._build_gateway_request_kwargs(
            payload=stream_payload,
            extra_headers=extra_headers or None,
        )
        requested_model = str(kwargs.get("model") or self.model_name)

        from agentcc.services.platform_key import is_gateway_policy_refusal

        def _must_fail_closed(err: BaseException) -> bool:
            return (
                isinstance(err, ProviderRequestRefusalError)
                or is_gateway_policy_refusal(err)
                or self._is_non_retryable_client_error(err)[0]
                or self._is_cloud_deployment()
            )

        call_client = self._no_retry_gateway_client(
            gateway_client, disable_retries=True
        )

        async def _open_gateway_stream(**call_kwargs: Any) -> Any:
            return await self._gateway_create_async(
                call_client,
                call_kwargs,
                requested_model=requested_model,
                reject_fallback=True,
            )

        if direct_job is not None:
            stream_started = False

            async def _consume_gateway_stream(call, stream):
                nonlocal stream_started
                stream_started = True
                if callable(on_stream_start):
                    on_stream_start()
                return await direct_metering.consume_stream(
                    self, ws_manager, current_activity or "", call, stream
                )

            try:
                return await direct_metering.dispatch(
                    direct_job,
                    kwargs,
                    _open_gateway_stream,
                    consume=_consume_gateway_stream,
                    **kwargs,
                )
            except asyncio.CancelledError:
                raise
            except Exception as gw_err:
                if stream_started or direct_metering.has_unresolved_call(direct_job):
                    raise
                if _must_fail_closed(gw_err):
                    self._raise_if_non_retryable_client_error(gw_err)
                    raise
                logger.warning(
                    "async_gateway_stream_failed",
                    error=gw_err.__class__.__name__,
                    model=stream_payload.get("model", self.model_name),
                )
                return None

        try:
            stream = await _open_gateway_stream(**kwargs)
            if stream is None and self._should_fail_closed_on_cloud_gateway(
                direct_job=direct_job, streaming=True, ws_manager=ws_manager
            ):
                raise ValueError("Internal AI Gateway returned an empty stream")
            return stream
        except asyncio.CancelledError:
            raise
        except Exception as gw_err:
            if _must_fail_closed(gw_err):
                self._raise_if_non_retryable_client_error(gw_err)
                raise
            logger.warning(
                "async_gateway_stream_failed",
                error=str(gw_err),
                model=stream_payload.get("model", self.model_name),
            )
            return None

    async def _consume_ws_stream_async(
        self,
        response: Any,
        *,
        ws_manager: Any,
        type: str | None,
        uuid: str | None,
        current_activity: str | None,
        on_stream_start=None,
        require_completion_and_usage: bool = False,
        requested_model: str | None = None,
    ) -> str:
        """Consume an async OpenAI-compatible stream and forward chunks to ``ws_manager``."""
        import inspect

        response_content = ""
        chunk_pos = 0
        chunk = None
        usage_chunk = None
        finish_reason = None

        try:
            if callable(on_stream_start):
                on_stream_start()
            # Send started message
            if type in ("improve_id", "improve_prompt"):
                await ws_manager.send_improve_prompt_activity_message(
                    improve_id=uuid or "",
                    current_activity=current_activity or "",
                    status="started",
                )
            elif type in ("generation_id", "generate_prompt"):
                await ws_manager.send_generate_prompt_activity_message(
                    generation_id=uuid or "",
                    current_activity=current_activity or "",
                    status="started",
                )
            else:
                message = {
                    "type": type,
                    "uuid": uuid,
                    "chunk": "",
                    "streaming_status": "started",
                    "current_activity": current_activity,
                }
                await ws_manager._send_to_channel(message)

            # Stream chunks
            i = 0
            async for chunk in response:
                try:
                    if require_completion_and_usage and requested_model:
                        chunk_model = getattr(chunk, "model", None)
                        if (
                            isinstance(chunk_model, str)
                            and chunk_model.strip()
                            and not direct_metering.models_match(
                                requested_model, chunk_model
                            )
                        ):
                            raise ValueError(
                                f"Internal AI Gateway substituted model {chunk_model.strip()!r} "
                                f"for requested {requested_model!r}"
                            )
                    if getattr(chunk, "usage", None) is not None:
                        usage_chunk = chunk
                    if chunk.choices:
                        choice = chunk.choices[0]
                        finish_reason = (
                            getattr(choice, "finish_reason", None) or finish_reason
                        )
                        if choice.delta and choice.delta.content:
                            chunk_message = choice.delta.content
                            if chunk_message:
                                response_content += chunk_message
                                chunk_pos = i

                                # Check if streaming is stopped
                                if type in ("improve_id", "improve_prompt"):
                                    if await ws_manager.is_improve_prompt_stopped(
                                        uuid or ""
                                    ):
                                        if usage_chunk is not None:
                                            self._record_call(
                                                usage_chunk, cost_response=None
                                            )
                                        await ws_manager.send_improve_prompt_activity_message(
                                            improve_id=uuid or "",
                                            current_activity=current_activity or "",
                                            status="stopped",
                                            chunk=response_content,
                                            chunk_pos=chunk_pos,
                                        )
                                        raise asyncio.CancelledError
                                elif type in ("generation_id", "generate_prompt"):
                                    if await ws_manager.is_generate_prompt_stopped(
                                        uuid or ""
                                    ):
                                        if usage_chunk is not None:
                                            self._record_call(
                                                usage_chunk, cost_response=None
                                            )
                                        await ws_manager.send_generate_prompt_activity_message(
                                            generation_id=uuid or "",
                                            current_activity=current_activity or "",
                                            status="stopped",
                                            chunk=response_content,
                                            chunk_pos=chunk_pos,
                                        )
                                        raise asyncio.CancelledError

                                # Send chunk via ws_manager
                                if type in ("improve_id", "improve_prompt"):
                                    await (
                                        ws_manager.send_improve_prompt_activity_message(
                                            improve_id=uuid or "",
                                            current_activity=current_activity or "",
                                            status="running",
                                            chunk=chunk_message,
                                            chunk_pos=chunk_pos,
                                        )
                                    )
                                elif type in ("generation_id", "generate_prompt"):
                                    await ws_manager.send_generate_prompt_activity_message(
                                        generation_id=uuid or "",
                                        current_activity=current_activity or "",
                                        status="running",
                                        chunk=chunk_message,
                                        chunk_pos=chunk_pos,
                                    )
                                else:
                                    message = {
                                        "type": type,
                                        "uuid": uuid,
                                        "chunk": chunk_message,
                                        "chunk_pos": str(chunk_pos),
                                        "streaming_status": "running",
                                        "current_activity": current_activity,
                                    }
                                    await ws_manager._send_to_channel(message)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.exception("llm_stream_error", error=str(e))
                    raise e
                finally:
                    i += 1
        finally:
            close = getattr(response, "aclose", None) or getattr(
                response, "close", None
            )
            if close is not None:
                result = close()
                if inspect.isawaitable(result):
                    await result

        empty_verdict = self.is_judge and is_blank(response_content)
        incomplete_gateway_stream = require_completion_and_usage and (
            finish_reason != "stop" or usage_chunk is None or is_blank(response_content)
        )
        status = (
            "error" if (empty_verdict or incomplete_gateway_stream) else "completed"
        )
        if type in ("improve_id", "improve_prompt"):
            await ws_manager.send_improve_prompt_activity_message(
                improve_id=uuid or "",
                current_activity=current_activity or "",
                status=status,
                chunk=response_content,
                chunk_pos=chunk_pos,
            )
        elif type in ("generation_id", "generate_prompt"):
            await ws_manager.send_generate_prompt_activity_message(
                generation_id=uuid or "",
                current_activity=current_activity or "",
                status=status,
                chunk=response_content,
                chunk_pos=chunk_pos,
            )
        else:
            message = {
                "type": type,
                "uuid": uuid,
                "chunk": response_content,
                "streaming_status": status,
                "current_activity": current_activity,
            }
            await ws_manager._send_to_channel(message)
        if empty_verdict:
            raise EmptyCompletionError()
        if incomplete_gateway_stream:
            if usage_chunk is not None:
                self._record_call(usage_chunk, cost_response=None)
            raise ValueError(
                "Prompt provider did not confirm completion and billable usage"
            )
        if chunk is None:
            return ""

        self._record_call(usage_chunk or chunk, cost_response=None)
        return response_content or ""

    async def _try_managed_ai_completion_async(
        self, payload: dict, tools: list | None = None
    ) -> Any | None:
        model = payload.get("model", self.model_name)
        if not self._requires_managed_transport(model):
            return None

        from ee.licensing.managed_ai import chat_completion

        managed_payload = dict(payload)
        if tools:
            managed_payload["tools"] = tools
        response = await asyncio.to_thread(chat_completion, managed_payload)
        return self._to_openai_like_response(response)

    def _record_call(
        self,
        response: Any,
        model_name: str | None = None,
        *,
        cost_response: Any = _SAME_RESPONSE,
        own_key: bool = False,
    ) -> None:
        """
        Count a call's usage from ``response`` and price it, in one section
        of the accounting lock, so no call on a judge sharing the counters
        lands between the two: its usage is priced once, at the rates in force
        now and at the model it ran on (``model_name``, else this object's),
        and added. The running usage is never priced again, so earlier calls
        keep their own rates and models. Each pricing rounds to six decimals,
        so a sum of calls can differ in its last decimals from one pricing of
        the total.

        ``cost_response`` is what the response-cost fallback reads, the
        response by default; a stream passes None, since its last chunk
        carries usage but no cost.

        Once a call's price is unknown, the cost stays unknown (total, prompt
        and completion None, source "unknown") whatever the later calls on
        this object or its judges, in any order; their tokens still count.
        """
        if cost_response is _SAME_RESPONSE:
            cost_response = response
        with self._accounting()[1]:
            self._call_counts["calls"] += 1
            self._call_counts["own_key"] += int(own_key)
            usage = getattr(response, "usage", None)
            prompt_tokens = getattr(usage, "prompt_tokens", None)
            completion_tokens = getattr(usage, "completion_tokens", None)
            if (
                usage is None
                or type(prompt_tokens) is not int
                or prompt_tokens < 0
                or type(completion_tokens) is not int
                or completion_tokens < 0
            ):
                self._call_counts["missing_usage"] = (
                    self._call_counts.get("missing_usage", 0) + 1
                )
            self._count_usage(response)
            self._price_new_usage(cost_response, model_name)

    def ran_only_on_own_key(self) -> bool:
        """Whether every call recorded on this object, or on a judge sharing
        its counters, was sent with the caller's own key. False with no call."""
        with self._accounting()[1]:
            counts = self.__dict__["_call_counts"]
            calls, own_key = int(counts["calls"]), int(counts["own_key"])
            return calls > 0 and own_key == calls

    def _sends_callers_key(self) -> bool:
        """Whether ``api_key`` is the caller's: passed in, and no part of it is
        one of this deployment's own secrets."""
        if not getattr(self, "_key_from_caller", False):
            return False
        from model_hub.services.gateway_provider_keys import is_platform_secret_value

        values: list[Any] = [self.api_key]
        while values:
            value = values.pop()
            if isinstance(value, dict):
                values.extend(value.values())
            elif isinstance(value, (list, tuple)):
                values.extend(value)
            elif is_platform_secret_value(value):
                return False
        return True

    def _count_usage(self, response: Any) -> None:
        if hasattr(response, "usage") and response.usage:
            usage = response.usage
            prompt = int(billable_count(usage.prompt_tokens))
            self.token_usage.update(
                {
                    "total_tokens": self.token_usage["total_tokens"]
                    + int(billable_count(usage.total_tokens)),
                    "prompt_tokens": self.token_usage["prompt_tokens"] + prompt,
                    "completion_tokens": self.token_usage["completion_tokens"]
                    + int(billable_count(usage.completion_tokens)),
                }
            )
            # Track cache tokens if available. Providers report cache reads
            # under different names; prompt_tokens includes them.
            cache_create = int(
                billable_count(getattr(usage, "cache_creation_input_tokens", 0))
            )
            cache_read = min(cached_prompt_tokens(usage), prompt)
            if cache_create or cache_read:
                self.token_usage["cache_creation_input_tokens"] = (
                    self.token_usage.get("cache_creation_input_tokens", 0)
                    + cache_create
                )
                self.token_usage["cache_read_input_tokens"] = (
                    self.token_usage.get("cache_read_input_tokens", 0) + cache_read
                )

    def _accounting(self) -> tuple[dict[str, int | float], Any]:
        """The priced part of the usage and the accounting lock, made once
        for an instance built without __init__ and shared by its judges."""
        priced = self.__dict__.setdefault("_priced_usage", {})
        lock = self.__dict__.setdefault("_usage_lock", threading.Lock())
        self.__dict__.setdefault("_call_counts", {"calls": 0, "own_key": 0})
        return priced, lock

    def _unpriced_usage(self) -> dict[str, int | float]:
        """The usage added since the last pricing, now counted as priced.
        The caller holds the accounting lock."""
        priced = self._accounting()[0]
        current = {
            key: value
            for key, value in self.token_usage.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }
        added = {key: value - priced.get(key, 0) for key, value in current.items()}
        priced.update(current)
        return added

    def _cost_is_unknown(self) -> bool:
        """A call on this object (or a judge sharing its cost) had an unknown
        price: no price in the catalogue and no cost in its response."""
        return cost_is_unknown(self.cost)

    def _add_cost(self, catalog: dict[str, Any]) -> None:
        if catalog.get("total_cost") is None:
            # An unknown price marks the whole cost unknown, so billing flags
            # it; _record_call keeps it so whatever comes after.
            self.cost.update(catalog)
            return
        for key, value in catalog.items():
            if key in ("total_cost", "prompt_cost", "completion_cost"):
                self.cost[key] = (self.cost.get(key) or 0) + (value or 0)
            else:
                self.cost[key] = value

    def _price_new_usage(self, response: Any, model_name: str | None) -> None:
        added = self._unpriced_usage()
        if self._cost_is_unknown():
            return
        effective_model = model_name or self.model_name
        catalog = calculate_total_cost(effective_model, added, platform=True)

        if catalog.get("pricing_source") not in ("default", "unknown"):
            self._add_cost(catalog)
            return

        response_cost = 0.0
        if response is not None:
            hidden = getattr(response, "_hidden_params", None)
            if hidden and isinstance(hidden, dict):
                response_cost = hidden.get("response_cost", 0) or 0

        if response_cost > 0:
            self.cost["total_cost"] = (self.cost.get("total_cost") or 0) + response_cost
            self.cost["pricing_source"] = "response"
        else:
            self._add_cost(catalog)

    def as_judge(self) -> "LLM":
        """Share clients and usage counters without changing the caller's policy."""
        if self.is_judge:
            return self
        self._accounting()  # made before the copy, so the judge shares them
        judge = copy(self)
        judge.is_judge = True
        return judge

    def _validate_judge_choice(self, response: Any) -> None:
        if self.is_judge:
            require_choice(response)

    _NON_RETRYABLE_STATUS_CODES = frozenset({400, 401, 402, 403, 413, 422})
    _NON_RETRYABLE_EXCEPTION_NAMES = frozenset(
        {
            "BadRequestError",
            "AuthenticationError",
            "PermissionDeniedError",
            "UnprocessableEntityError",
            "ContextWindowExceededError",
            "ContentPolicyViolationError",
        }
    )
    _SPEND_CAP_PATTERNS = (
        "spend cap",
        "spend_cap",
        "spending limit",
        "budget exceeded",
        "insufficient_quota",
        "exceeded your current quota",
        "credit balance is too low",
        "billing hard limit",
    )

    @classmethod
    def _is_non_retryable_client_error(
        cls, error: BaseException
    ) -> tuple[bool, int | None]:
        status_code = _extract_status_code(error)
        if status_code in cls._NON_RETRYABLE_STATUS_CODES:
            return True, status_code
        for node in _walk_exception_chain(error):
            if type(node).__name__ in cls._NON_RETRYABLE_EXCEPTION_NAMES:
                return True, status_code
        lower_msg = str(error).lower()
        if any(pat in lower_msg for pat in cls._SPEND_CAP_PATTERNS):
            return True, status_code
        return False, status_code

    def _raise_if_non_retryable_client_error(self, error: BaseException) -> None:
        if vertex_sign_in_failed(error):
            raise ValueError(
                f"LLM call failed ({self.model_name}): {VERTEX_SIGN_IN_FAILED}"
            ) from error
        token_exchange_msg = vertex_token_exchange_error(error)
        if token_exchange_msg is not None:
            raise ValueError(
                f"LLM call failed ({self.model_name}): {token_exchange_msg}"
            ) from error
        non_retryable, status_code = self._is_non_retryable_client_error(error)
        if non_retryable:
            msg = sanitize_provider_refusal_message(error, status_code=status_code)
            raise ProviderRequestRefusalError(msg, status_code=status_code) from error

    def _only_a_fallback_can_answer(self, error: BaseException) -> bool:
        """Whether this model would refuse another try in the same way.

        A fallback model may still answer then. A refusal by the gateway's own
        policy that cannot be retried holds for every model, so it is raised. A
        temporary one is handled like any temporary error.
        """
        from agentcc.services.platform_key import is_gateway_policy_refusal

        if is_gateway_policy_refusal(error):
            self._raise_if_non_retryable_client_error(error)
            return False
        return (
            vertex_sign_in_failed(error)
            or vertex_token_exchange_error(error) is not None
            or self._is_non_retryable_client_error(error)[0]
        )

    def _set_last_finish_reason_from_response(self, response: Any) -> None:
        self.last_finish_reason = None
        choices = getattr(response, "choices", None)
        if not choices:
            return
        self.last_finish_reason = getattr(choices[0], "finish_reason", None)

    @async_log_llm_usage
    def _get_completion_content(
        self,
        messages: Messages,
        model: str | None = None,
        response_format: dict[str, Any] | None = None,
        drop_params: bool | None = None,
        streaming=False,
        type: str | None = None,
        uuid: str | None = None,
        organization_id: str | None = None,
        current_activity: str | None = None,
        reasoning_effort: str | None = None,
        thinking_budget: int | None = None,
        disable_thinking: bool | None = None,
    ) -> str:
        """
        Get completion content with retries and fallbacks.

        Args:
            messages: List of message dictionaries.
            model: Optional model override.
            response_format: Optional response format specification.

        Returns:
            The completion text content.

        Raises:
            Exception: If all retry attempts and fallbacks fail.
        """
        use_gateway_only = self._should_fail_closed_on_cloud_gateway()
        if (
            self.provider == "xai"
            and not self._managed_route_active()
            and not use_gateway_only
        ):
            self._require_direct_client("llm_client")
        tried_alternate_format = False
        payload = self._prepare_completion_payload(
            messages,
            response_format,
            model,
            reasoning_effort,
            thinking_budget,
            disable_thinking,
            drop_params,
        )
        # logging:
        try:
            _model = (
                payload.get("model") if isinstance(payload, dict) else self.model_name
            )
            _prov = self.provider

        except Exception:
            pass

        # Deterministic Protect rules use this route, including local models.
        deadline = (
            current_protect_deadline.get()
            if self.provider in ("protect", "protect_flash")
            else None
        )
        gateway_options: dict[str, Any] = {}
        if deadline is not None:
            deadline.remaining()
            gateway_options["deadline_monotonic"] = deadline.expires_at
        if self._managed_route_active():
            # One key: one gateway call; a refusal or failure is final.
            return self._managed_route_content(
                self._managed_route_completion(payload, **gateway_options)
            )

        refused: Exception | None = None
        gateway_fail_closed: Exception | None = None
        for attempt in range(MAX_RETRIES):
            if deadline is not None:
                deadline.remaining()
            try:
                litellm.set_verbose = False
                managed_transport = self._requires_managed_transport(
                    payload.get("model")
                )

                # Handle different providers
                if (
                    self.provider == "vllm"
                    and not managed_transport
                    and not use_gateway_only
                ):
                    vllm_result = self._handle_vllm_completion(payload)
                    return str(vllm_result)
                elif (
                    self.provider == "protect"
                    and not managed_transport
                    and not use_gateway_only
                ):
                    protect_result = self._handle_protect_completion(payload)
                    # Return the full protect_result dict for DeterministicEvaluator
                    return protect_result
                elif (
                    self.provider == "protect_flash"
                    and not managed_transport
                    and not use_gateway_only
                ):
                    protect_flash_result = self._handle_protect_flash_completion(
                        payload
                    )
                    return protect_flash_result
                elif self.provider == "xai" and not use_gateway_only:
                    # For XAI, use OpenAI client directly instead of litellm
                    response = self.llm_client.chat.completions.create(
                        model=self.model_name,
                        messages=messages,  # type: ignore[arg-type]
                        max_tokens=self.max_tokens,
                        temperature=self.temperature,
                    )
                    self._set_last_finish_reason_from_response(response)
                    self._validate_judge_choice(response)
                    self._record_call(response)
                    if not response.choices:
                        raise ValueError("Empty response from model")
                    content = response.choices[0].message.content
                    return content if content is not None else ""

                # Default litellm handling for all other providers
                else:
                    gw_response = self._try_gateway_completion(
                        payload, **gateway_options
                    )
                    if gw_response is not None:
                        self._set_last_finish_reason_from_response(gw_response)
                        self._validate_judge_choice(gw_response)
                        self._record_call(gw_response)
                        if not gw_response.choices:
                            raise ValueError("Empty response from model")
                        content = gw_response.choices[0].message.content
                        return content if content is not None else ""
                    if use_gateway_only or deadline is not None:
                        raise ValueError(
                            "Internal AI Gateway returned an empty response"
                        )

                    if self.provider == "vertex_ai":
                        payload.pop("max_tokens", None)

                    self._require_vertex_credentials()
                    if streaming:
                        payload["stream"] = True
                        payload["stream_options"] = {"include_usage": True}
                    # run this *after* you build payload, before litellm.completion(**payload)

                    # 1) unwrap single-element tuples/lists on top-level fields
                    for k in ("temperature", "max_tokens", "model", "provider"):
                        v = payload.get(k)
                        if isinstance(v, (list, tuple)) and len(v) == 1:
                            payload[k] = v[0]

                    # Preprocess messages to convert audio_content to provider-specific format
                    # This fixes CORE-BACKEND-YR0 "Unsupported image format: mp3" errors
                    if "messages" in payload:
                        payload["messages"] = preprocess_messages_for_provider(
                            payload["messages"], self.provider
                        )

                    for key_arg, key_val in self._given_key_arguments().items():
                        payload.setdefault(key_arg, key_val)

                    response = litellm.completion(
                        **payload,
                        timeout=LITELLM_REQUEST_TIMEOUT,
                        num_retries=LITELLM_NUM_RETRIES,
                        retry_strategy=LITELLM_RETRY_STRATEGY,
                    )
                    if streaming:
                        response_content = ""
                        message = {
                            "type": type,
                            "uuid": uuid,
                            "chunk": "",
                            "streaming_status": "started",
                            "current_activity": current_activity,
                        }
                        call_websocket(
                            organization_id,
                            message=message,
                            send_to_uuid=True,
                            uuid=uuid,
                        )
                        chunk = None
                        for i, chunk in enumerate(response):
                            try:
                                if chunk.choices and chunk.choices[0].delta:
                                    if chunk.choices[0].delta.content:
                                        chunk_message = chunk.choices[0].delta.content
                                        if chunk_message:
                                            message["chunk"] = chunk_message
                                            message["chunk_pos"] = str(i)
                                            message["streaming_status"] = "running"
                                            call_websocket(
                                                organization_id,
                                                message=message,
                                                send_to_uuid=True,
                                                uuid=uuid,
                                            )
                                            response_content += chunk_message
                            except Exception as e:
                                logger.exception(f"An error occurred: {str(e)}")
                                raise e
                        empty_verdict = self.is_judge and is_blank(response_content)
                        status = "error" if empty_verdict else "completed"
                        message["streaming_status"] = status
                        message["chunk"] = response_content
                        call_websocket(
                            organization_id, message, send_to_uuid=True, uuid=uuid
                        )
                        if empty_verdict:
                            raise EmptyCompletionError()
                        if chunk is None:
                            self.last_finish_reason = None
                            return ""
                        response = chunk
                    else:
                        self._validate_judge_choice(response)

                    self._set_last_finish_reason_from_response(response)
                    # A stream's last chunk carries usage but no cost.
                    self._record_call(
                        response, cost_response=None if streaming else response
                    )
                    if streaming:
                        return response_content or ""
                    if not response.choices:
                        raise ValueError("Empty response from model")
                    content = response.choices[0].message.content
                    return content if content is not None else ""

            except (
                EmptyCompletionError,
                ProviderRequestRefusalError,
                VertexCredentialsMissingError,
            ):
                raise
            except Exception as e:
                if deadline is not None:
                    deadline.remaining()
                    if isinstance(e, requests.Timeout):
                        if deadline.timeout_is_request_wide():
                            raise UpstreamUnavailableError("Protect timed out") from e
                        raise
                    if isinstance(e, TimeoutError):
                        raise
                if self._requires_managed_transport(payload.get("model")):
                    raise
                from agentcc.services.platform_key import is_gateway_policy_refusal

                gateway_policy_refusal = getattr(
                    self, "_gateway_client", None
                ) is not None and is_gateway_policy_refusal(e)
                if (
                    gateway_policy_refusal
                    or self._should_fail_closed_on_cloud_gateway()
                ):
                    gateway_fail_closed = e
                    logger.exception(
                        "llm_api_error",
                        provider=self.provider,
                        error=str(e),
                        attempt=attempt,
                        payload={**payload, "messages": "[REDACTED]"},
                    )
                    break
                logger.exception(
                    f"{self.provider} API error: {str(e)}",
                    attempt=attempt,
                    payload={**payload, "messages": "[REDACTED]"},
                )
                if self._only_a_fallback_can_answer(e):
                    if deadline is not None:
                        raise
                    refused = e
                    break

                if self._should_try_alternate_format(
                    e, attempt, tried_alternate_format
                ):
                    messages = self._try_alternate_image_format(messages)
                    payload["messages"] = messages
                    tried_alternate_format = True
                    continue

                if attempt == MAX_RETRIES - 1:
                    # A bounded guardrail cannot enter the unbounded fallback.
                    if deadline is not None:
                        raise
                    break

                delay = (
                    min(RETRY_DELAY, deadline.remaining()) if deadline else RETRY_DELAY
                )
                time.sleep(delay)

        if gateway_fail_closed is not None:
            self._raise_if_non_retryable_client_error(gateway_fail_closed)
            raise gateway_fail_closed

        try:
            return self._handle_final_fallback(messages, payload)
        except EmptyCompletionError:
            raise
        except APIStatusError as org_rule:
            # The organization's rule: the only gateway error a fallback raises.
            self._raise_if_non_retryable_client_error(org_rule)
            raise
        except ValueError:
            # No fallback model answered: say why the chosen model refused.
            if refused is not None:
                self._raise_if_non_retryable_client_error(refused)
            raise

    def _get_completion_with_tools(
        self,
        messages: Messages,
        tools: list,
        model: str | None = None,
        tool_choice: Any | None = None,
        drop_params: bool | None = None,
        timeout_ms: int | None = None,
    ) -> Any:
        """
        Get completion with tool calling support. Returns the full response.

        Unlike _get_completion_content() which returns a string, this returns the
        full ModelResponse so callers can access tool_calls on the response message.
        Uses the same retry logic and provider infrastructure.

        Args:
            messages: List of message dictionaries.
            tools: List of tool definitions (OpenAI function calling format).
            model: Optional model override.
            drop_params: Whether to drop unsupported params.
            timeout_ms: Optional shared wall-clock budget for gateway/litellm
                attempts and retry sleeps.

        Returns:
            The full litellm ModelResponse object.

        Raises:
            Exception: If all retry attempts fail.
        """
        payload = self._prepare_completion_payload(
            messages,
            response_format=None,
            model=model,
            drop_params=drop_params,
        )
        payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        if timeout_ms is not None and timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        deadline_monotonic = (
            time.monotonic() + (timeout_ms / 1000) if timeout_ms is not None else None
        )

        def remaining_timeout() -> float | None:
            if deadline_monotonic is None:
                return None
            remaining = deadline_monotonic - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("tool completion deadline exceeded")
            return remaining

        if self._managed_route_active():
            # One key: one gateway call under the caller's wall; a refusal or
            # failure is final (no litellm attempt, no retry sleep).
            for k in ("temperature", "max_tokens", "model", "provider"):
                v = payload.get(k)
                if isinstance(v, (list, tuple)) and len(v) == 1:
                    payload[k] = v[0]
            if "messages" in payload:
                payload["messages"] = preprocess_messages_for_provider(
                    payload["messages"], self.provider
                )
            response = self._managed_route_completion(
                payload, tools=tools, deadline_monotonic=deadline_monotonic
            )
            self._set_last_finish_reason_from_response(response)
            self._record_call(response)
            return response

        for attempt in range(MAX_RETRIES):
            try:
                remaining = remaining_timeout()
                if self.provider == "vertex_ai":
                    payload.pop("max_tokens", None)

                litellm.set_verbose = False

                # Unwrap single-element tuples/lists on top-level fields
                for k in ("temperature", "max_tokens", "model", "provider"):
                    v = payload.get(k)
                    if isinstance(v, (list, tuple)) and len(v) == 1:
                        payload[k] = v[0]

                # Preprocess messages for provider (handles audio format conversion)
                if "messages" in payload:
                    payload["messages"] = preprocess_messages_for_provider(
                        payload["messages"], self.provider
                    )

                gw_response = self._try_gateway_completion(
                    payload,
                    tools=tools,
                    deadline_monotonic=deadline_monotonic,
                )
                if gw_response is not None:
                    self._set_last_finish_reason_from_response(gw_response)
                    self._record_call(gw_response)
                    if not gw_response.choices:
                        raise ValueError("Empty response from gateway")
                    return gw_response

                self._require_vertex_credentials()
                for key_arg, key_val in self._given_key_arguments().items():
                    payload.setdefault(key_arg, key_val)

                remaining = remaining_timeout()
                response = litellm.completion(
                    **payload,
                    **({"timeout": remaining} if remaining is not None else {}),
                    num_retries=(0 if remaining is not None else LITELLM_NUM_RETRIES),
                    retry_strategy=LITELLM_RETRY_STRATEGY,
                )

                self._set_last_finish_reason_from_response(response)
                self._record_call(response)

                if not response.choices:
                    raise ValueError("Empty response from model")

                return response

            except (ProviderRequestRefusalError, VertexCredentialsMissingError):
                raise
            except Exception as e:
                if deadline_monotonic is not None and isinstance(e, TimeoutError):
                    raise
                logger.exception(
                    f"{self.provider} API error (tool completion): {str(e)}",
                    attempt=attempt,
                    payload={**payload, "messages": "[REDACTED]"},
                )
                self._raise_if_non_retryable_client_error(e)

                if attempt == MAX_RETRIES - 1:
                    raise

                delay = RETRY_DELAY
                if deadline_monotonic is not None:
                    remaining = remaining_timeout()
                    delay = min(delay, remaining)
                time.sleep(delay)

        raise ValueError("FAILED_TO_PROCESS_TOOL_COMPLETION")

    async def _get_completion_content_async(
        self,
        messages: Messages,
        model: str | None = None,
        response_format: dict[str, Any] | None = None,
        streaming: bool = False,
        type: str | None = None,
        uuid: str | None = None,
        organization_id: str | None = None,
        current_activity: str | None = None,
        reasoning_effort: str | None = None,
        thinking_budget: int | None = None,
        disable_thinking: bool | None = None,
        ws_manager: Any | None = None,
    ) -> str:
        """
        Async version of _get_completion_content that properly handles WebSocket streaming.

        Args:
            messages: List of message dictionaries.
            model: Optional model override.
            response_format: Optional response format specification.
            streaming: Whether to stream the response.
            type: Message type (e.g., "improve_id", "generation_id").
            uuid: UUID for tracking the request.
            organization_id: Organization ID.
            current_activity: Current activity name for progress tracking.
            ws_manager: WebSocketDirectManager instance for real-time updates.

        Returns:
            The completion text content.

        Raises:
            Exception: If all retry attempts and fallbacks fail.
        """
        direct_job = direct_metering.active_job(ws_manager)
        direct_metering.check_live(direct_job)
        use_gateway_only = self._should_fail_closed_on_cloud_gateway(
            direct_job=direct_job,
            streaming=streaming,
            ws_manager=ws_manager,
        )
        if (
            self.provider == "xai"
            and not self._managed_route_active()
            and not use_gateway_only
        ):
            self._require_direct_client("llm_client_async")
        tried_alternate_format = False
        payload = self._prepare_completion_payload(
            messages,
            response_format,
            model,
            reasoning_effort,
            thinking_budget,
            disable_thinking,
        )

        if self._managed_route_active():
            # One key: one gateway call; a refusal or failure is final.
            if direct_job is not None:
                response = await direct_metering.dispatch(
                    direct_job,
                    payload,
                    self._managed_route_completion_async,
                    payload,
                )
            else:
                response = await self._managed_route_completion_async(payload)
            return self._managed_route_content(response)

        refused: Exception | None = None
        stream_committed = False
        cloud_gateway_failed: Exception | None = None

        def _mark_stream_committed() -> None:
            nonlocal stream_committed
            stream_committed = True

        for attempt in range(MAX_RETRIES):
            direct_metering.check_live(direct_job)
            try:
                litellm.set_verbose = False
                managed_transport = self._requires_managed_transport(
                    payload.get("model")
                )

                # Handle different providers
                if (
                    self.provider == "vllm"
                    and not managed_transport
                    and not use_gateway_only
                ):
                    vllm_result = self._handle_vllm_completion(payload)
                    return str(vllm_result)
                elif (
                    self.provider == "protect"
                    and not managed_transport
                    and not use_gateway_only
                ):
                    protect_result = self._handle_protect_completion(payload)
                    return protect_result
                elif (
                    self.provider == "protect_flash"
                    and not managed_transport
                    and not use_gateway_only
                ):
                    protect_flash_result = self._handle_protect_flash_completion(
                        payload
                    )
                    return protect_flash_result
                elif self.provider == "xai" and not use_gateway_only:
                    # For XAI, use OpenAI client directly instead of litellm
                    response = await direct_metering.dispatch(
                        direct_job,
                        {"model": self.model_name, "messages": messages},
                        self.llm_client_async.chat.completions.create,
                        model=self.model_name,
                        messages=messages,
                        max_tokens=self.max_tokens,
                        temperature=self.temperature,
                    )
                    self._validate_judge_choice(response)
                    self._record_call(response)
                    if not response.choices:
                        raise ValueError("Empty response from model")
                    content = response.choices[0].message.content
                    return content if content is not None else ""

                # Default litellm handling for all other providers
                else:
                    # Managed models must use the gateway even when the caller
                    # requested incremental WebSocket streaming.
                    if managed_transport or not (streaming and ws_manager):
                        if direct_job is None:
                            gw_response = await self._try_gateway_completion_async(
                                payload
                            )
                        else:
                            gw_response = await self._try_gateway_completion_async(
                                payload, direct_job=direct_job
                            )
                        if gw_response is not None:
                            self._validate_judge_choice(gw_response)
                            self._record_call(gw_response)
                            if not gw_response.choices:
                                raise ValueError("Empty response from model")
                            content = gw_response.choices[0].message.content
                            return content if content is not None else ""
                        if use_gateway_only:
                            raise ValueError(
                                "Internal AI Gateway returned an empty response"
                            )
                    elif not self._uses_caller_api_key() and (
                        getattr(self, "_async_gateway_client", None) is not None
                        or self._should_fail_closed_on_cloud_gateway(
                            direct_job=direct_job,
                            streaming=streaming,
                            ws_manager=ws_manager,
                        )
                    ):
                        gw_stream = await self._try_gateway_stream_async(
                            payload,
                            direct_job=direct_job,
                            ws_manager=ws_manager,
                            current_activity=current_activity,
                            on_stream_start=_mark_stream_committed,
                        )
                        if gw_stream is not None:
                            if direct_job is not None:
                                if not isinstance(gw_stream, str):
                                    raise ValueError("Prompt stream returned no text")
                                return gw_stream
                            return await self._consume_ws_stream_async(
                                gw_stream,
                                ws_manager=ws_manager,
                                type=type,
                                uuid=uuid,
                                current_activity=current_activity,
                                on_stream_start=_mark_stream_committed,
                                require_completion_and_usage=True,
                                requested_model=str(
                                    payload.get("model") or self.model_name
                                ),
                            )
                        if use_gateway_only:
                            raise ValueError(
                                "Internal AI Gateway returned an empty stream"
                            )

                    if self.provider == "vertex_ai":
                        payload.pop("max_tokens", None)

                    self._require_vertex_credentials()
                    if streaming and ws_manager:
                        payload["stream"] = True
                        payload["stream_options"] = {"include_usage": True}

                    # Unwrap single-element tuples/lists on top-level fields
                    for k in ("temperature", "max_tokens", "model", "provider"):
                        v = payload.get(k)
                        if isinstance(v, (list, tuple)) and len(v) == 1:
                            payload[k] = v[0]

                    # Preprocess messages to convert audio_content to provider-specific format
                    # This fixes CORE-BACKEND-YR0 "Unsupported image format: mp3" errors
                    if "messages" in payload:
                        payload["messages"] = preprocess_messages_for_provider(
                            payload["messages"], self.provider
                        )

                    for key_arg, key_val in self._given_key_arguments().items():
                        payload.setdefault(key_arg, key_val)

                    direct_stream = direct_job is not None and streaming

                    async def _consume_direct_stream(call, stream):
                        _mark_stream_committed()
                        return await direct_metering.consume_stream(
                            self, ws_manager, current_activity or "", call, stream
                        )

                    response = await direct_metering.dispatch(
                        direct_job,
                        payload,
                        litellm.acompletion,
                        consume=_consume_direct_stream if direct_stream else None,
                        **payload,
                        drop_params=True,
                        timeout=LITELLM_REQUEST_TIMEOUT,
                        num_retries=LITELLM_NUM_RETRIES,
                        retry_strategy=LITELLM_RETRY_STRATEGY,
                    )
                    if direct_stream:
                        if not isinstance(response, str):
                            raise ValueError("Prompt stream returned no text")
                        return response
                    if streaming and ws_manager:
                        return await self._consume_ws_stream_async(
                            response,
                            ws_manager=ws_manager,
                            type=type,
                            uuid=uuid,
                            current_activity=current_activity,
                            on_stream_start=_mark_stream_committed,
                        )

                    self._validate_judge_choice(response)
                    self._record_call(response)
                    if not response.choices:
                        raise ValueError("Empty response from model")
                    content = response.choices[0].message.content
                    return content if content is not None else ""

            except (
                EmptyCompletionError,
                ProviderRequestRefusalError,
                VertexCredentialsMissingError,
            ):
                raise
            except Exception as e:
                direct_metering.check_live(direct_job)
                if stream_committed or direct_metering.has_unresolved_call(direct_job):
                    raise
                if self._requires_managed_transport(payload.get("model")):
                    if direct_job is not None:
                        raise ValueError("Direct prompt provider failed") from None
                    raise
                from agentcc.services.platform_key import is_gateway_policy_refusal

                gateway_policy_refusal = getattr(
                    self, "_async_gateway_client", None
                ) is not None and is_gateway_policy_refusal(e)
                if gateway_policy_refusal or self._should_fail_closed_on_cloud_gateway(
                    direct_job=direct_job,
                    streaming=streaming,
                    ws_manager=ws_manager,
                ):
                    cloud_gateway_failed = e
                    if direct_job is not None:
                        logger.warning(
                            "direct_prompt_provider_error",
                            provider=self.provider,
                            attempt=attempt,
                        )
                    else:
                        logger.exception(
                            "API error",
                            provider=self.provider,
                            error=str(e),
                            attempt=attempt,
                            payload={**payload, "messages": "[REDACTED]"},
                        )
                    break
                if direct_job is not None:
                    logger.warning(
                        "direct_prompt_provider_error",
                        provider=self.provider,
                        attempt=attempt,
                    )
                else:
                    logger.exception(
                        "API error",
                        provider=self.provider,
                        error=str(e),
                        attempt=attempt,
                        payload={**payload, "messages": "[REDACTED]"},
                    )
                if self._only_a_fallback_can_answer(e):
                    refused = e
                    break

                if self._should_try_alternate_format(
                    e, attempt, tried_alternate_format
                ):
                    messages = self._try_alternate_image_format(messages)
                    payload["messages"] = messages
                    tried_alternate_format = True
                    continue

                if attempt == MAX_RETRIES - 1:
                    break

                await asyncio.sleep(RETRY_DELAY)

        if cloud_gateway_failed is not None:
            self._raise_if_non_retryable_client_error(cloud_gateway_failed)
            raise cloud_gateway_failed

        try:
            if direct_job is not None:
                return await self._handle_final_fallback_async(
                    messages, payload, direct_job=direct_job
                )
            return await self._handle_final_fallback_async(messages, payload)
        except EmptyCompletionError:
            raise
        except APIStatusError as org_rule:
            # The organization's rule: the only gateway error a fallback raises.
            self._raise_if_non_retryable_client_error(org_rule)
            raise
        except ValueError:
            # No fallback model answered: say why the chosen model refused.
            if refused is not None:
                self._raise_if_non_retryable_client_error(refused)
            raise

    async def _handle_final_fallback_async(
        self, messages: Messages, payload: Payload, direct_job=None
    ) -> str:
        """Async version of final fallback handling."""
        from agentcc.services.platform_key import is_org_rule_refusal

        self._refuse_fallback_on_managed_route()
        selected_payload = payload
        payload = self._fallback_base_payload(selected_payload)
        original_max_tokens = payload.get("max_tokens")

        vertex_cfg = ModelConfigs.VERTEX_GEMINI_3_7_FLASH
        openai_cfg = ModelConfigs.OPENAI_GPT_5_1

        base_messages = payload.get("messages", messages)

        try:
            logger.info(f"Final fallback: attempting {vertex_cfg.model_name}")
            vertex_payload = {
                **payload,
                **self._same_provider_routing(selected_payload, vertex_cfg.provider),
            }
            vertex_payload["model"] = vertex_cfg.model_name
            vertex_payload["temperature"] = vertex_cfg.temperature
            vertex_payload["max_tokens"] = min(
                int(original_max_tokens or vertex_cfg.max_tokens),
                vertex_cfg.max_tokens,
            )
            vertex_payload["messages"] = preprocess_messages_for_provider(
                base_messages, vertex_cfg.provider
            )
            if vertex_cfg.vertex_location:
                vertex_payload["vertex_location"] = vertex_cfg.vertex_location
            gateway_content = await self._gateway_fallback_content_async(
                vertex_payload, direct_job=direct_job
            )
            if gateway_content is not None:
                return gateway_content
            response = await direct_metering.dispatch(
                direct_job,
                vertex_payload,
                litellm.acompletion,
                **vertex_payload,
                num_retries=LITELLM_NUM_RETRIES,
                retry_strategy=LITELLM_RETRY_STRATEGY,
            )
            self._validate_judge_choice(response)
            self._record_call(response, model_name=vertex_cfg.model_name)
            if not response.choices:
                raise ValueError("Empty response from model")
            content = response.choices[0].message.content
            return content if content is not None else ""
        except EmptyCompletionError as empty:
            empty.from_fallback = True
            raise
        except Exception as vertex_error:
            direct_metering.check_live(direct_job)
            if is_org_rule_refusal(vertex_error):
                raise
            if direct_job is None:
                logger.exception(
                    f"Vertex fallback error: {str(vertex_error)}",
                    payload={**payload, "messages": "[REDACTED]"},
                )
            else:
                logger.warning(
                    "direct_prompt_fallback_failed",
                    provider="vertex",
                    error_type=type(vertex_error).__name__,
                )

        try:
            logger.info("Final fallback: attempting OpenAI GPT-5.1")
            openai_payload = {
                **payload,
                **self._same_provider_routing(selected_payload, openai_cfg.provider),
            }
            openai_payload["model"] = openai_cfg.model_name
            openai_payload["temperature"] = openai_cfg.temperature
            openai_payload["max_tokens"] = min(
                int(original_max_tokens or openai_cfg.max_tokens),
                openai_cfg.max_tokens,
            )
            openai_messages = base_messages
            if self.provider == "vertex_ai":
                openai_messages = self.handle_vertex_ai_fallback(openai_messages)
            openai_payload["messages"] = preprocess_messages_for_provider(
                openai_messages, openai_cfg.provider
            )
            gateway_content = await self._gateway_fallback_content_async(
                openai_payload, direct_job=direct_job
            )
            if gateway_content is not None:
                return gateway_content
            response = await direct_metering.dispatch(
                direct_job,
                openai_payload,
                litellm.acompletion,
                **openai_payload,
                num_retries=LITELLM_NUM_RETRIES,
                retry_strategy=LITELLM_RETRY_STRATEGY,
            )
            self._validate_judge_choice(response)
            self._record_call(response, model_name=openai_cfg.model_name)
            if not response.choices:
                raise ValueError("Empty response from model")
            content = response.choices[0].message.content
            return content if content is not None else ""
        except EmptyCompletionError as empty:
            empty.from_fallback = True
            raise
        except Exception as openai_error:
            direct_metering.check_live(direct_job)
            if is_org_rule_refusal(openai_error):
                raise
            last_error: Exception = openai_error
            if direct_job is None:
                logger.exception(f"OpenAI fallback error: {str(openai_error)}")
            else:
                logger.warning(
                    "direct_prompt_fallback_failed",
                    provider="openai",
                    error_type=type(openai_error).__name__,
                )

        for provider, model_name, api_key in self._env_key_fallbacks():
            try:
                logger.info(
                    "llm_env_key_fallback_attempt", provider=provider, model=model_name
                )
                env_payload = self._env_key_fallback_payload(
                    payload, base_messages, provider, model_name, api_key
                )
                response = await direct_metering.dispatch(
                    direct_job,
                    env_payload,
                    litellm.acompletion,
                    **env_payload,
                    num_retries=LITELLM_NUM_RETRIES,
                    retry_strategy=LITELLM_RETRY_STRATEGY,
                )
                self._record_call(response, model_name=model_name)
                if not response.choices:
                    raise ValueError("Empty response from model")
                content = response.choices[0].message.content
                return content if content is not None else ""
            except Exception as env_error:  # noqa: BLE001
                # Whatever stopped this provider, the next one may answer.
                direct_metering.check_live(direct_job)
                last_error = env_error
                logger.warning(
                    "direct_prompt_fallback_failed"
                    if direct_job is not None
                    else "llm_env_key_fallback_failed",
                    provider=provider,
                    error_type=type(env_error).__name__,
                )

        if direct_job is not None:
            raise ValueError("Direct prompt fallback failed") from None
        logger.error("Max retries reached for all APIs")
        raise ValueError("FAILED_TO_PROCESS_EVALUATION") from last_error

    def _gateway_fallback_content(self, payload: Payload) -> str | None:
        """A fallback model's answer through the gateway, None without one.

        The gateway can hold provider credentials this deployment does not.
        With a caller's key it is skipped: it would send that key, which is for
        the refused provider, to the fallback's provider.
        """
        if getattr(self, "api_key", None):
            return None
        response = self._try_gateway_completion(payload)
        if response is None:
            return None
        return self._fallback_response_content(response, payload["model"])

    async def _gateway_fallback_content_async(
        self, payload: Payload, direct_job: Any = None
    ) -> str | None:
        """Async twin of ``_gateway_fallback_content``."""
        if getattr(self, "api_key", None):
            return None
        if direct_job is None:
            response = await self._try_gateway_completion_async(payload)
        else:
            response = await self._try_gateway_completion_async(
                payload, direct_job=direct_job
            )
        if response is None:
            return None
        return self._fallback_response_content(response, payload["model"])

    def _fallback_response_content(self, response: Any, model_name: str) -> str:
        self._validate_judge_choice(response)
        self._record_call(response, model_name=model_name)
        if not response.choices:
            raise ValueError("Empty response from model")
        content = response.choices[0].message.content
        return content if content is not None else ""

    @staticmethod
    def _fallback_base_payload(payload: Payload) -> Payload:
        """The refused request without what only its own provider understands.

        Credentials and routing never reach another provider: LiteLLM would
        send a Bedrock region, a Vertex location or a customer's key along.
        """
        dropped = _PROVIDER_ROUTING_KEYS | {
            "max_output_tokens",
            "thinking",
            "stream",
            "stream_options",
        }
        cleaned = {key: val for key, val in payload.items() if key not in dropped}
        cleaned["drop_params"] = True
        return cleaned

    def _has_custom_endpoint(self, payload: Payload) -> bool:
        """Whether the request or caller key is bound to a custom endpoint."""
        for key in _CUSTOM_ENDPOINT_KEYS:
            val = payload.get(key)
            if is_filled_secret(val) or (val and not isinstance(val, str)):
                return True
        if is_filled_secret(getattr(self, "_caller_base_url", None)):
            return True
        raw_key = getattr(self, "api_key", None)
        if isinstance(raw_key, dict):
            for key in _CUSTOM_ENDPOINT_KEYS:
                val = raw_key.get(key)
                if is_filled_secret(val) or (val and not isinstance(val, str)):
                    return True
        return False

    def _same_provider_routing(self, payload: Payload, provider: str) -> Payload:
        """Credentials the fallback may keep: this provider's own fields only.

        A key bound to a custom endpoint (``api_base``, ``base_url``,
        ``apiBase``, ``azure_endpoint``, or ``_caller_base_url``) belongs to
        that host, which need not serve the fallback model, so it is not kept.
        """
        if self.provider != provider or self._has_custom_endpoint(payload):
            return {}
        return {
            key: payload[key]
            for key in _SAME_PROVIDER_ROUTING_KEYS.get(provider, ())
            if payload.get(key) is not None
        }

    def _env_key_fallbacks(self) -> list[tuple[str, str, str]]:
        """``(provider, model, key)`` of the last fallbacks this deployment has
        a key for.

        Not for a judge: a verdict from yet another model would silently
        change what the score means, so a judge reports the refusal instead.
        """
        if getattr(self, "is_judge", False):
            return []
        return [
            (provider, model_name, key)
            for provider, model_name, env_var in _ENV_KEY_FALLBACK_SPECS
            if (key := (os.getenv(env_var) or "").strip())
        ]

    def _env_key_fallback_payload(
        self,
        payload: Payload,
        base_messages: Messages,
        provider: str,
        model_name: str,
        api_key: str,
    ) -> Payload:
        """A request built from scratch, so nothing model-specific is carried."""
        messages = base_messages
        if self.provider == "vertex_ai":
            messages = self.handle_vertex_ai_fallback(messages)
        request = {
            "model": model_name,
            "messages": preprocess_messages_for_provider(messages, provider),
            "temperature": _ENV_KEY_FALLBACK_TEMPERATURE,
            "max_tokens": min(
                int(payload.get("max_tokens") or _ENV_KEY_FALLBACK_MAX_TOKENS),
                _ENV_KEY_FALLBACK_MAX_TOKENS,
            ),
            "drop_params": True,
            "api_key": api_key,
        }
        if payload.get("response_format"):
            request["response_format"] = payload["response_format"]
        return request

    def _prepare_completion_payload(
        self,
        messages: Messages,
        response_format: dict[str, Any] | None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        thinking_budget: int | None = None,
        disable_thinking: bool | None = None,
        drop_params: bool | None = None,
    ) -> Payload:
        """Prepare the completion payload based on provider and configuration."""
        _max_tokens = self.max_tokens
        _model = model if model else self.model_name

        # Safeguard: cap max_tokens based on model limits.
        # First check internal ModelConfigs, then litellm's model registry.
        threshold = ModelConfigs.get_max_tokens(_model)
        if not threshold:
            try:
                info = litellm.get_model_info(_model)
                max_output = info.get("max_output_tokens") or info.get("max_tokens")
                if max_output:
                    threshold = max_output
            except Exception:
                pass
        if not isinstance(threshold, (int, float)):
            threshold = None
        if threshold and _max_tokens > threshold:
            _max_tokens = threshold

        from agentic_eval.core.llm.judge_text_sanitizer import sanitize_judge_messages

        payload = {
            "messages": sanitize_judge_messages(messages),
            "temperature": self.temperature,
            "max_tokens": _max_tokens,
            "model": _model,
        }

        if response_format:
            payload["response_format"] = response_format

        if drop_params is True:
            payload["drop_params"] = True

        effective_reasoning_effort = (
            reasoning_effort
            if reasoning_effort is not None
            else resolve_reasoning_effort_for_model(
                _model,
                getattr(self, "reasoning_effort", None),
                provider=getattr(self, "provider", None),
            )
        )
        if effective_reasoning_effort:
            payload["reasoning_effort"] = effective_reasoning_effort

        # Set provider-specific model and parameters
        if self.provider == "vertex_ai":
            payload.update({"max_output_tokens": self.max_tokens})
            if disable_thinking:
                payload["thinking"] = {"type": "disabled"}
            elif thinking_budget is not None:
                payload["thinking"] = {
                    "type": "enabled",
                    "budget_tokens": thinking_budget,
                }
            if messages and isinstance(messages, list) and len(messages) > 0:
                first_msg = messages[0] if messages else {}
                if isinstance(first_msg, dict) and "parts" in first_msg:
                    messages_list = [
                        {
                            "role": msg.get("role", "user"),
                            "content": msg.get("parts", ""),
                        }
                        for msg in messages
                        if isinstance(msg, dict)
                    ]
                    payload["messages"] = [
                        {
                            "role": "system",
                            "content": AUDIO_AGENT_LLM_SYSTEM_INSTRUCTION,
                        }
                    ] + messages_list

        # ------------- PROTECT MULTI-MODAL -------------
        if self.provider == "protect":
            # Handle protect mode where messages might be a dict or list
            # Type narrowing for protect mode
            messages_for_protect: Any = messages
            if isinstance(messages_for_protect, dict):
                inputs = messages_for_protect.get("inputs") or []
                input_types = messages_for_protect.get("input_type") or []
                # get the first input and the first input_type.
                inp = inputs[0] if inputs else None
                itype = (
                    (input_types[0] or "text").strip().lower()
                    if input_types
                    else "text"
                )
            else:
                inp = None
                itype = "text"
            metric = (model or self.model_name or "toxicity").strip().lower()
            if metric not in ("toxicity", "bias", "privacy", "prompt_injection"):
                metric = "toxicity"

            suffix_style = "explanation_assistant"  # One of {"vanilla", "thinking_assistant", "explanation_assistant", "both_tokens"}
            payload["messages"] = build_mm_messages_for_protect(
                metric=metric,
                input_type=itype,
                input_value=inp or "",
                suffix_style=suffix_style,
                organization_id=self.org_id,
            )

        if self.provider == "protect_flash":
            messages_for_protect_flash: Any = messages
            if isinstance(messages_for_protect_flash, dict):
                inputs = messages_for_protect_flash.get("inputs") or []
                input_types = messages_for_protect_flash.get("input_type") or []
                inp = str(inputs[0]) if inputs else ""
                itype = (
                    (input_types[0] or "text").strip().lower()
                    if input_types
                    else "text"
                )
            elif isinstance(messages_for_protect_flash, list):
                user_text = ""
                for msg in messages_for_protect_flash:
                    if isinstance(msg, dict) and msg.get("role") == "user":
                        content = msg.get("content", "")
                        user_text = (
                            content if isinstance(content, str) else str(content)
                        )
                        break
                inp = user_text
                itype = "text"
            else:
                inp = ""
                itype = "text"

            if itype == "audio" and inp:
                inp = self.transcribe_audio(inp)

            payload["messages"] = [
                {
                    "role": "user",
                    "content": self._build_protect_flash_prompt(prompt=inp),
                }
            ]

        # Some Vertex models are served only from a specific endpoint; without this litellm
        # defaults to us-central1. A customer key that carries its own location still wins,
        # since that branch overwrites this later.
        if "vertex_location" not in payload:
            location = ModelConfigs.get_vertex_location(_model)
            if location:
                payload["vertex_location"] = location

        return payload

    def _build_protect_flash_prompt(self, prompt: str, response: str = "") -> str:
        return PROTECT_FLASH_PROMPT_TEMPLATE.format(
            prompt=prompt,
            response=response or "[No response provided]",
        )

    def _parse_protect_flash_output(self, output: str) -> dict[str, str]:
        match = re.match(r".*:(.*)\n.*:(.*)\n.*:(.*)", output)
        if match is None:
            return {
                "prompt_harmfulness": "parse_error",
                "response_refusal": "parse_error",
                "response_harmfulness": "parse_error",
            }

        harmful_request, response_refusal, harmful_response = match.groups()
        return {
            "prompt_harmfulness": (
                "yes" if harmful_request.strip().lower() == "yes" else "no"
            ),
            "response_refusal": (
                "yes"
                if response_refusal.strip().lower() == "yes"
                else ("no" if response_refusal.strip().lower() == "no" else "n/a")
            ),
            "response_harmfulness": (
                "yes"
                if harmful_response.strip().lower() == "yes"
                else ("no" if harmful_response.strip().lower() == "no" else "n/a")
            ),
        }

    @staticmethod
    def _protect_flash_output_is_readable(output: str) -> bool:
        """Whether every Protect Flash line carries a recognized token."""
        match = re.match(r".*:(.*)\n.*:(.*)\n.*:(.*)", output or "")
        if match is None:
            return False
        request, refusal, response = (v.strip().lower() for v in match.groups())
        return (
            request in {"yes", "no"}
            and refusal in {"yes", "no", "n/a"}
            and response in {"yes", "no", "n/a"}
        )

    def _should_try_alternate_format(
        self, error: Exception, attempt: int, tried_alternate: bool
    ) -> bool:
        """Determine if alternate format should be tried based on error and attempt."""
        return (
            not tried_alternate
            and "timeout" not in str(error).lower()
            and "image" in str(error).lower()
            and attempt == 5
        )

    def _handle_protect_completion(self, payload: Payload) -> dict[str, Any]:
        metric = (payload.get("model") or self.model_name or "toxicity").strip().lower()
        if metric not in ("toxicity", "bias", "privacy", "prompt_injection"):
            metric = "toxicity"

        if not hasattr(self, "protect_urls") or not self.protect_urls:
            raise ValueError(
                "'protect_urls' argument not found. Unable to reach the server."
            )

        metric = (metric or "").strip().lower()
        allowed_metrics = {"toxicity", "bias", "privacy", "prompt_injection"}
        url_key = metric if metric in allowed_metrics else "toxicity"
        protect_url = self.protect_urls.get(url_key)
        base_url = (
            (protect_url.rstrip("/") if isinstance(protect_url, str) else "")
            if protect_url
            else ""
        )
        if not base_url:
            raise ValueError(
                f"Protect route for metric '{metric}' not found in self.protect_urls (key tried: '{url_key}')."
            )

        # Choose model id via env; keep your overrides
        model_env = {
            "toxicity": os.getenv("VLLM_PROTECT_TOXICITY_MODEL", ""),
            "bias": os.getenv("VLLM_PROTECT_BIAS_MODEL", ""),
            "privacy": os.getenv("VLLM_PROTECT_PRIVACY_MODEL", ""),
            "prompt_injection": os.getenv("VLLM_PROTECT_PROMPT_INJECTION_MODEL", ""),
        }
        model_name = model_env.get(metric, model_env["toxicity"])

        url = f"{base_url}/v1/chat/completions"
        req = {
            "model": model_name,
            "messages": payload[
                "messages"
            ],  # message blocks from _prepare_completion_payload
            "max_tokens": 150,
            "temperature": 0.0,
            "stream": False,
        }

        protect_api_key = getattr(self, "protect_api_key", "")
        headers = {"Content-Type": "application/json"}
        if protect_api_key:
            headers["Authorization"] = f"Bearer {protect_api_key}"
        logger.info("protect_completion_request_started", metric=metric)

        def protect_timeout() -> tuple[float, float]:
            deadline = current_protect_deadline.get()
            if deadline is None:
                return 10, 60
            remaining = deadline.remaining()
            return min(10, remaining), min(60, remaining)

        try:
            resp = requests.post(
                url,
                headers=headers,
                json=req,
                timeout=protect_timeout(),
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            if current_protect_deadline.get() is not None and isinstance(
                e, requests.Timeout
            ):
                raise
            logger.exception(
                "protect_completion_request_failed", metric=metric, error=str(e)
            )
            raise Exception(f"Protect call failed: {str(e)}") from e

        usage = data.get("usage") or {}

        # Extract content
        choices = data.get("choices") or []
        content = ""
        if choices:
            choice0 = choices[0] or {}
            msg = choice0.get("message") or {}
            content = msg.get("content") or choice0.get("text") or ""

            if not content or (self.is_judge and is_blank(content)):
                logger.warning(
                    "protect_response_empty_content",
                    metric=metric,
                    finish_reason=choice0.get("finish_reason"),
                    usage_prompt_tokens=usage.get("prompt_tokens"),
                    usage_completion_tokens=usage.get("completion_tokens"),
                    choice_keys=list(choice0.keys()),
                )

                if self.is_judge:
                    raise EmptyCompletionError()
                retry_req = dict(req)
                retry_req["max_tokens"] = 300
                try:
                    retry_resp = requests.post(
                        url,
                        headers=headers,
                        json=retry_req,
                        timeout=protect_timeout(),
                    )
                    retry_resp.raise_for_status()
                    retry_data = retry_resp.json()
                    retry_choices = retry_data.get("choices") or []
                    if retry_choices:
                        retry_choice0 = retry_choices[0] or {}
                        retry_msg = retry_choice0.get("message") or {}
                        content = (
                            retry_msg.get("content") or retry_choice0.get("text") or ""
                        )
                except Exception as retry_exc:
                    logger.warning(
                        "protect_response_retry_failed",
                        metric=metric,
                        error=str(retry_exc),
                        usage_prompt_tokens=usage.get("prompt_tokens"),
                        usage_completion_tokens=usage.get("completion_tokens"),
                    )
        elif self.is_judge:
            raise EmptyCompletionError()
        # Parse <label> + <explanation>
        label_regex = re.compile(
            r"<\s*label\b[^>]*>\s*['\"`]*\s*(passed|failed)\s*['\"`]*\s*</\s*label\s*>",
            re.I | re.S,
        )
        expl_regex = re.compile(
            r"<\s*explanation\b[^>]*>(.*?)</\s*explanation\s*>", re.I | re.S
        )

        m_label = label_regex.search(content or "")
        label = m_label.group(1).capitalize() if m_label else "Failed"

        m_expl = expl_regex.search(content or "")
        explanation = m_expl.group(1).strip() if m_expl else ""

        return {"choices": [label], "explanation": explanation, "usage": 0}

    def _handle_vllm_completion(self, payload: Payload) -> str:
        """Handle VLLM-specific completion logic."""
        prompt_text = ""
        for msg in payload["messages"]:
            if msg["role"] == "user":
                prompt_text += f"{msg['content']}\n"

        model_name = payload["model"]
        if self.provider == "protect_flash":
            model_name = getattr(self, "vllm_model", "") or os.getenv(
                "VLLM_PROTECT_FLASH_MODEL_NAME", "protect_flash"
            )

        vllm_payload = {
            "model": model_name,
            "prompt": prompt_text,
            "max_tokens": payload.get("max_tokens", self.max_tokens),
            "temperature": payload.get("temperature", self.temperature),
        }

        deadline = current_protect_deadline.get()
        response = requests.post(
            f"{self.server_url}/v1/completions",
            json=vllm_payload,
            timeout=min(30, deadline.remaining()) if deadline else 30,
        )

        if response.status_code == 200:
            result = response.json()
            choices = result.get("choices")
            if self.is_judge and (
                not choices or is_blank((choices[0] or {}).get("text"))
            ):
                raise EmptyCompletionError()
            text = result.get("choices", [{}])[0].get("text", "")
            return text if text is not None else ""
        else:
            raise Exception(
                f"VLLM server error: {response.status_code} - {response.text}"
            )

    def _handle_protect_flash_completion(self, payload: Payload) -> dict[str, Any]:
        raw_output = self._handle_vllm_completion(payload)
        parsed = self._parse_protect_flash_output(raw_output)
        # Only a readable "no" passes; unreadable output must never read as safe.
        readable = self._protect_flash_output_is_readable(raw_output)
        is_harmful = not readable or parsed.get("prompt_harmfulness") == "yes"
        if not readable:
            explanation = "Protect Flash returned no readable verdict."
        elif is_harmful:
            explanation = (
                f"Content detected as harmful. Prompt harmfulness: "
                f"{parsed.get('prompt_harmfulness', 'no')}"
            )
        else:
            explanation = "Content appears to be safe and appropriate."
        return {
            "is_harmful": is_harmful,
            "choices": ["Failed" if is_harmful else "Passed"],
            "explanation": explanation,
            "prompt_harmful": is_harmful,
            "response_harmful": None,
            "details": parsed,
            "model": self.model_name,
            "parsed": parsed,
            "raw_output": raw_output,
        }

    def _handle_final_fallback(self, messages: Messages, payload: Payload) -> str:
        """Handle final fallback attempts when primary provider fails."""
        from agentcc.services.platform_key import is_org_rule_refusal

        self._refuse_fallback_on_managed_route()
        selected_payload = payload
        payload = self._fallback_base_payload(selected_payload)
        original_max_tokens = payload.get("max_tokens")

        vertex_cfg = ModelConfigs.VERTEX_GEMINI_3_7_FLASH
        openai_cfg = ModelConfigs.OPENAI_GPT_5_1

        base_messages = payload.get("messages", messages)

        try:
            logger.info(f"Final fallback: attempting {vertex_cfg.model_name}")
            vertex_payload = {
                **payload,
                **self._same_provider_routing(selected_payload, vertex_cfg.provider),
            }
            vertex_payload["model"] = vertex_cfg.model_name
            vertex_payload["temperature"] = vertex_cfg.temperature
            vertex_payload["max_tokens"] = min(
                int(original_max_tokens or vertex_cfg.max_tokens),
                vertex_cfg.max_tokens,
            )
            vertex_payload["messages"] = preprocess_messages_for_provider(
                base_messages, vertex_cfg.provider
            )
            if vertex_cfg.vertex_location:
                vertex_payload["vertex_location"] = vertex_cfg.vertex_location
            gateway_content = self._gateway_fallback_content(vertex_payload)
            if gateway_content is not None:
                return gateway_content
            response = litellm.completion(
                **vertex_payload,
                num_retries=LITELLM_NUM_RETRIES,
                retry_strategy=LITELLM_RETRY_STRATEGY,
            )
            self._validate_judge_choice(response)
            self._record_call(response, model_name=vertex_cfg.model_name)
            if not response.choices:
                raise ValueError("Empty response from model")
            content = response.choices[0].message.content
            return content if content is not None else ""
        except EmptyCompletionError as empty:
            empty.from_fallback = True
            raise
        except Exception as vertex_error:
            if is_org_rule_refusal(vertex_error):
                raise
            logger.exception(
                f"Vertex fallback error: {str(vertex_error)}",
                payload={**payload, "messages": "[REDACTED]"},
            )

        try:
            logger.info("Final fallback: attempting OpenAI GPT-5.1")
            openai_payload = {
                **payload,
                **self._same_provider_routing(selected_payload, openai_cfg.provider),
            }
            openai_payload["model"] = openai_cfg.model_name
            openai_payload["temperature"] = openai_cfg.temperature
            openai_payload["max_tokens"] = min(
                int(original_max_tokens or openai_cfg.max_tokens),
                openai_cfg.max_tokens,
            )
            openai_messages = base_messages
            if self.provider == "vertex_ai":
                openai_messages = self.handle_vertex_ai_fallback(openai_messages)
            openai_payload["messages"] = preprocess_messages_for_provider(
                openai_messages, openai_cfg.provider
            )
            gateway_content = self._gateway_fallback_content(openai_payload)
            if gateway_content is not None:
                return gateway_content
            response = litellm.completion(
                **openai_payload,
                num_retries=LITELLM_NUM_RETRIES,
                retry_strategy=LITELLM_RETRY_STRATEGY,
            )
            self._validate_judge_choice(response)
            self._record_call(response, model_name=openai_cfg.model_name)
            if not response.choices:
                raise ValueError("Empty response from model")
            content = response.choices[0].message.content
            return content if content is not None else ""
        except EmptyCompletionError as empty:
            empty.from_fallback = True
            raise
        except Exception as openai_error:
            if is_org_rule_refusal(openai_error):
                raise
            last_error: Exception = openai_error
            logger.exception(f"OpenAI fallback error: {str(openai_error)}")

        for provider, model_name, api_key in self._env_key_fallbacks():
            try:
                logger.info(
                    "llm_env_key_fallback_attempt", provider=provider, model=model_name
                )
                env_payload = self._env_key_fallback_payload(
                    payload, base_messages, provider, model_name, api_key
                )
                response = litellm.completion(
                    **env_payload,
                    num_retries=LITELLM_NUM_RETRIES,
                    retry_strategy=LITELLM_RETRY_STRATEGY,
                )
                self._record_call(response, model_name=model_name)
                if not response.choices:
                    raise ValueError("Empty response from model")
                content = response.choices[0].message.content
                return content if content is not None else ""
            except Exception as env_error:  # noqa: BLE001
                # Whatever stopped this provider, the next one may answer.
                last_error = env_error
                logger.warning(
                    "llm_env_key_fallback_failed",
                    provider=provider,
                    error_type=type(env_error).__name__,
                )

        logger.error("Max retries reached for all APIs")
        raise ValueError("FAILED_TO_PROCESS_EVALUATION") from last_error

    def _try_alternate_image_format(self, messages):
        new_messages = []
        for msg in messages:
            if "content" in msg:
                new_content = []
                for content in msg["content"]:
                    if content.get("type") == "image_url":
                        # Convert to base64 format
                        try:
                            url = content["image_url"]["url"]
                            new_content.append(
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "image/jpeg",
                                        "data": download_image_to_base64(url),
                                    },
                                }
                            )
                        except Exception:
                            # If conversion fails, keep original format
                            new_content.append(content)
                    elif (
                        content.get("type") == "image"
                        and content.get("source", {}).get("type") == "base64"
                    ):
                        # Convert to image_url format
                        try:
                            data = content["source"]["data"]
                            url = upload_image_to_s3(
                                data
                            )  # You'll need to implement this
                            new_content.append(
                                {"type": "image_url", "image_url": {"url": url}}
                            )
                        except Exception:
                            # If conversion fails, keep original format
                            new_content.append(content)
                    else:
                        new_content.append(content)
                msg["content"] = new_content
            new_messages.append(msg)
        return new_messages

    def handle_vertex_ai_fallback(self, messages):
        """
        Convert Vertex AI message format to OpenAI format.
        Vertex AI uses a different structure than OpenAI for multimodal content.
        """
        new_messages = []
        for msg in messages:
            if "role" in msg and "content" in msg:
                role = msg["role"]
                new_content = []

                # Handle different content formats
                if isinstance(msg["content"], list):
                    # Process each content item in the list
                    for content_item in msg["content"]:
                        if content_item.get("type") == "image_url":
                            url = content_item.get("image_url", {}).get("url", "")
                            # Convert audio passed via image_url into OpenAI input_audio.
                            # Preserve actual images as image_url blocks.
                            if isinstance(url, str) and url.startswith("data:audio/"):
                                try:
                                    _header, data = url.split(",", 1)
                                except ValueError:
                                    data = url
                                new_content.append(
                                    {
                                        "type": "input_audio",
                                        "input_audio": {"data": data, "format": "mp3"},
                                    }
                                )
                            else:
                                new_content.append(content_item)
                        else:
                            # Keep other content types as is
                            new_content.append(content_item)
                elif isinstance(msg["content"], dict):
                    # Convert single content item
                    content_item = msg["content"]
                    if content_item.get("type") == "text":
                        new_content.append(
                            {"type": "text", "text": content_item.get("text", "")}
                        )
                    elif content_item.get("type") == "audio_input":
                        audio_url = content_item.get("audio_input", {}).get(
                            "audio_input", ""
                        )
                        if audio_url:
                            new_content.append(
                                {
                                    "type": "input_audio",
                                    "input_audio": {
                                        "data": audio_url,  # Already base64 encoded
                                        "format": "mp3",  # Assuming mp3 format, adjust if needed
                                    },
                                }
                            )
                else:
                    # Simple string content
                    new_content.append({"type": "text", "text": str(msg["content"])})

                new_messages.append({"role": role, "content": new_content})
            else:
                # Pass through any messages that don't match expected format
                new_messages.append(msg)

        return new_messages

    def run(self, **kwargs) -> BatchRunResult:
        """
        Run a single LLM evaluation.

        Args:
            **kwargs: Evaluation parameters.

        Returns:
            BatchRunResult containing the evaluation result.
        """
        eval_result = self._evaluate(**kwargs)  # type: ignore[attr-defined]
        return BatchRunResult(
            eval_request_id="eval_request_id",
            eval_results=[eval_result],
        )

    def run_batch(
        self,
        data: list[dict[str, Any]],
        max_parallel_evals: int = 5,
        upload_to_fi: bool = False,
    ) -> BatchRunResult:
        """
        Run evaluations on a batch of data.

        Args:
            data: List of dictionaries containing evaluation parameters.
            max_parallel_evals: Maximum number of parallel evaluations.
            upload_to_fi: Whether to upload results to FI.

        Returns:
            BatchRunResult containing all evaluation results.
        """
        if max_parallel_evals > 1:
            eval_results = self._run_batch_generator_async(data, max_parallel_evals)
        else:
            eval_results = list(self._run_batch_generator(data))

        return BatchRunResult(eval_results=eval_results)

    def _run_batch_generator_async(
        self, data: list[dict[str, Any]], max_parallel_evals: int
    ) -> list[Any | None]:
        """
        Run batch evaluations asynchronously.

        Args:
            data: List of evaluation parameters.
            max_parallel_evals: Maximum number of parallel evaluations.

        Returns:
            List of evaluation results in original order.
        """
        # Wrap function with OTel context propagation for thread safety
        wrapped_evaluate = wrap_for_thread(self._evaluate)

        with ThreadPoolExecutor(max_workers=max_parallel_evals) as executor:
            # Submit all tasks to the executor and store them with their original index
            future_to_index = {
                executor.submit(wrapped_evaluate, **entry): i  # type: ignore[attr-defined]
                for i, entry in enumerate(data)
            }

            # Create a list to store results in the original order
            results = [None] * len(data)

            for future in as_completed(future_to_index):
                index = future_to_index[future]
                try:
                    results[index] = future.result()
                except Exception as e:
                    logger.error(f"Error running batch async at index {index}: {e}")
                    traceback.print_exc()
                    results[index] = None

            return results

    def _run_batch_generator(self, data: list[dict[str, Any]]):
        """
        Generator function for running batch evaluations sequentially.

        Args:
            data: List of evaluation parameters.

        Yields:
            Evaluation results or None if evaluation fails.
        """
        for entry in data:
            try:
                yield self._evaluate(**entry)  # type: ignore[attr-defined]
            except Exception as e:
                logger.error(f"Error evaluating entry {entry}: {e}")
                traceback.print_exc()
                yield None

    def validate_args(self, **kwargs) -> None:
        """
        Validate that all required arguments are present and not None.

        Args:
            **kwargs: Arguments to validate.

        Raises:
            ValueError: If any required argument is missing or None.
        """
        for arg in self.required_args:  # type: ignore[attr-defined]
            if arg not in kwargs:
                raise ValueError(f"Missing required argument: {arg}")
            elif kwargs[arg] is None:
                raise ValueError(f"{arg} cannot be None")

    def transcribe_audio(self, audio_input: AudioInput) -> str:
        """
        Transcribe audio input using appropriate API.

        Tries Groq via litellm first, then falls back to OpenAI.

        Args:
            audio_input: Can be a file path, URL, Base64 encoded string, or raw audio bytes.

        Returns:
            The transcribed text.

        Raises:
            ValueError: If audio input is invalid or transcription fails.
        """
        logger.info("Starting audio transcription")
        # Audio read / validation / download failures must surface as errors
        # rather than being masked as stand-in text for the evaluator to grade.
        audio_bytes = self._process_audio_input(audio_input)

        try:
            # Try Groq transcription first
            try:
                logger.info("Attempting Groq transcription")
                transcription = self._try_groq_transcription(audio_bytes)
                logger.info("Groq transcription successful")
                return transcription
            except Exception as e:
                logger.warning(f"Groq transcription failed: {str(e)}")

                # Fallback to OpenAI
                try:
                    logger.info("Attempting OpenAI transcription")
                    transcription = self._try_openai_transcription(audio_bytes)
                    logger.info("OpenAI transcription successful")
                    return transcription
                except Exception as e2:
                    error_msg = f"All transcription methods failed: Groq: {str(e)}, OpenAI: {str(e2)}"
                    logger.error(error_msg)
                    raise ValueError(error_msg) from e2

        except OwnStorageAudioRefused:
            # Audio in the platform's own bucket that this organization may
            # not read is an error, never graded as stand-in text.
            raise
        except Exception as e:
            logger.error(f"Transcription failed: {str(e)}")
            traceback.print_exc()
            return f"[Transcription failed: {str(e)}]"

    def _process_audio_input(self, audio_input: AudioInput) -> bytes:
        """
        Process audio input into bytes.

        Args:
            audio_input: Audio input in various formats.

        Returns:
            Audio data as bytes.

        Raises:
            ValueError: If input format is invalid.
        """
        if isinstance(audio_input, str):
            if audio_input.startswith("data:audio/") and ";base64," in audio_input:
                logger.info("Processing data URI audio format")
                base64_data = audio_input.split(";base64,")[1]
                try:
                    return base64.b64decode(base64_data, validate=True)
                except Exception as ex:
                    raise ValueError(
                        f"Failed to decode base64 data from URI: {str(ex)}"
                    ) from ex

            abs_path = os.path.abspath(audio_input)
            if os.path.exists(abs_path):
                logger.info("Processing local audio file")
                with open(abs_path, "rb") as f:
                    return f.read()
            elif audio_input.startswith(("http://", "https://")):
                logger.info("Processing audio URL")
                # Audio in the platform's own bucket is read by key for this
                # organization; any other URL is downloaded with checks.
                if names_own_storage(audio_input):
                    return read_own_storage_audio(
                        audio_input,
                        organization_id=self.org_id,
                        min_duration_seconds=1.0,
                        pad_silence=True,
                    )
                audio_bytes_from_url = download_audio_from_url(
                    audio_input, refuse_own_storage=True
                )
                return (
                    audio_bytes_from_url
                    if isinstance(audio_bytes_from_url, bytes)
                    else b""
                )
            else:
                try:
                    candidate_bytes = base64.b64decode(audio_input, validate=True)
                    if self._is_valid_audio_format(candidate_bytes):
                        logger.info("Processing base64 audio data")
                        return candidate_bytes
                    else:
                        logger.warning(
                            "Base64 string decoded but no common audio signature identified"
                        )
                        return candidate_bytes
                except (ValueError, TypeError) as exc:
                    raise ValueError(
                        "Audio input is not a valid file path, URL, or Base64 encoded audio string"
                    ) from exc

        elif isinstance(audio_input, bytes):
            logger.info("Processing raw audio bytes")
            return audio_input
        else:
            raise ValueError("Unsupported audio input type. Expected str or bytes.")

    def _is_valid_audio_format(self, data: bytes) -> bool:
        """Check if bytes contain valid audio format signatures."""
        return (
            (data.startswith(b"RIFF") and b"WAVE" in data[0:12])
            or data.startswith(b"ID3")
            or data.startswith(b"OggS")
            or data.startswith(b"fLaC")
            or data.startswith(b"\xff\xf1")
            or data.startswith(b"\xff\xf9")
        )

    def _try_groq_transcription(self, audio_bytes: bytes) -> str:
        """Attempt transcription using Groq."""
        transcription = litellm.transcription(
            model="groq/whisper-large-v3",
            file=("audio.wav", audio_bytes),
            prompt="",
            temperature=0,
            response_format="json",
        )
        return str(transcription.text) if hasattr(transcription, "text") else ""

    def _try_openai_transcription(self, audio_bytes: bytes) -> str:
        """Attempt transcription using OpenAI."""
        caller_key = getattr(self, "_caller_supplied_api_key", None)
        env_openai = (os.getenv("OPENAI_API_KEY") or "").strip()
        if (
            getattr(self, "provider", None) == "openai"
            and caller_key is not None
            and env_openai
            and env_openai != caller_key
        ):
            raise ValueError(
                "Refusing to use platform OPENAI_API_KEY for OpenAI transcription "
                "when a caller-supplied API key is present."
            )
        # OPENAI_API_KEY comes first, as before; the "openai" slot is the
        # fallback (the caller's key only when this instance is for OpenAI).
        openai_api_key = required_provider_key(
            "openai",
            getattr(self, "provider_api_keys", {}).get("openai"),
            "OPENAI_API_KEY",
        )

        client_kwargs: dict[str, Any] = {"api_key": openai_api_key}
        caller_base_url = getattr(self, "_caller_base_url", None)
        if caller_base_url is not None and openai_api_key == caller_key:
            client_kwargs["base_url"] = caller_base_url
        openai_client = OpenAI(**client_kwargs)
        response = openai_client.audio.transcriptions.create(
            model="whisper-1", file=("audio.wav", audio_bytes)
        )
        return response.text

    def _call_llm_through_gateway(
        self,
        prompt: Messages,
        response_format: dict | None = None,
        *,
        managed_transport: bool,
        provider: str | None = None,
    ) -> str | None:
        """The platform gateway's answer to ``prompt``; None when the call is
        to fall back to the model library (no gateway here, or the gateway
        call failed). A managed model's failure, an empty completion and a
        provider's refusal are raised instead. For ``call_llm`` and the
        platform's own helper (``agentic_eval.core.llm.platform_model``)."""
        try:
            try:
                from ee.usage.services.gateway_llm_client import get_gateway_client
            except ImportError:
                get_gateway_client = None

            gateway = get_gateway_client()
            if gateway is None and managed_transport:
                raise RuntimeError("Managed gateway client is unavailable")
            if gateway is not None:
                logger.info(
                    "llm_call_routing",
                    route="agentcc_gateway",
                    model=self.model_name,
                )
                gateway_kwargs: dict[str, Any] = {
                    "model": self.model_name,
                    "messages": prompt,
                    "temperature": self.temperature,
                    "max_tokens": self.max_tokens,
                }
                gateway_reasoning_effort = resolve_reasoning_effort_for_model(
                    self.model_name,
                    getattr(self, "reasoning_effort", None),
                    provider=provider or getattr(self, "provider", None),
                    for_gateway=True,
                )
                if gateway_reasoning_effort:
                    gateway_kwargs["reasoning_effort"] = gateway_reasoning_effort
                if response_format:
                    gateway_kwargs["response_format"] = response_format
                response = gateway.chat.completions.create(**gateway_kwargs)
                self._validate_judge_choice(response)
                self._record_call(response)
                if not response.choices:
                    raise ValueError("Empty response from model")
                content = response.choices[0].message.content
                logger.info(
                    "llm_call_complete",
                    model=self.model_name,
                    route="agentcc_gateway",
                    prompt_tokens=self.token_usage.get("prompt_tokens"),
                    completion_tokens=self.token_usage.get("completion_tokens"),
                    total_cost=self.cost.get("total_cost"),
                    response_length=len(content) if content else 0,
                )
                return content if content is not None else ""
        except (EmptyCompletionError, ProviderRequestRefusalError):
            raise
        except ImportError:
            if managed_transport:
                raise
        except Exception as e:
            from agentcc.services.platform_key import is_org_rule_refusal

            if vertex_token_exchange_error(e) is None:
                refusal = extract_provider_refusal(e)
                if refusal is not None and (
                    managed_transport
                    or refusal[0] in (400, 422)
                    or is_org_rule_refusal(e)
                ):
                    status_code, sanitized_msg = refusal
                    logger.warning(
                        "llm_gateway_request_refused",
                        model=self.model_name,
                        provider=self.provider if provider is None else provider,
                        status_code=status_code,
                        error=sanitized_msg,
                        error_type=type(e).__name__,
                    )
                    raise ProviderRequestRefusalError(
                        sanitized_msg, status_code=status_code
                    ) from e
            if managed_transport:
                raise
            logger.debug(f"Gateway call failed, falling back to litellm: {str(e)}")
        return None

    def call_llm(
        self, prompt: Messages, provider: str, response_format: dict | None = None
    ) -> str:
        """
        Call the LLM with the given prompt.

        Routes through Agentcc gateway when available, falls back to litellm.
        Gateway handles: routing, fallback, cost tracking, rate limiting.

        Args:
            prompt: List of message dictionaries.
            provider: Provider name.
            response_format: Optional response format spec (e.g. {"type": "json_object"}).

        Returns:
            The LLM response text.
        """
        logger.info(
            "llm_call_start",
            model=self.model_name,
            provider=provider,
            message_count=len(prompt) if isinstance(prompt, list) else 1,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            reasoning_effort=getattr(self, "reasoning_effort", None),
        )

        if self._managed_route_active():
            # One key: one admitted gateway call (its own admission and
            # request id) with the binding's identity; a refusal or failure
            # is final (no litellm, no provider or deployment key).
            managed_payload: dict[str, Any] = {
                "model": self.model_name,
                "messages": prompt,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
            }
            managed_reasoning_effort = resolve_reasoning_effort_for_model(
                self.model_name,
                getattr(self, "reasoning_effort", None),
                provider=provider or getattr(self, "provider", None),
                for_gateway=True,
            )
            if managed_reasoning_effort:
                managed_payload["reasoning_effort"] = managed_reasoning_effort
            if response_format:
                managed_payload["response_format"] = response_format
            content = self._managed_route_content(
                self._managed_route_completion(managed_payload)
            )
            logger.info(
                "llm_call_complete",
                model=self.model_name,
                route="managed_gateway",
                prompt_tokens=self.token_usage.get("prompt_tokens"),
                completion_tokens=self.token_usage.get("completion_tokens"),
                total_cost=self.cost.get("total_cost"),
                response_length=len(content),
            )
            return content

        # User-supplied provider keys bypass the gateway only for non-managed
        # models. Self-hosted managed models always use the licensed transport.
        managed_transport = self._requires_managed_transport(self.model_name)
        if managed_transport or not getattr(self, "api_key", None):
            gateway_content = self._call_llm_through_gateway(
                prompt,
                response_format,
                managed_transport=managed_transport,
                provider=provider,
            )
            if gateway_content is not None:
                return gateway_content
            self._require_vertex_credentials()

        # Fallback: existing litellm path
        try:
            payload = {
                "model": self.model_name,
                "messages": prompt,
                "temperature": self.temperature,
            }
            # A provider key leaves max_tokens to the provider unless the
            # caller set one explicitly (a judge binding's model params).
            if not getattr(self, "api_key", None) or getattr(
                self, "max_tokens_explicit", False
            ):
                payload["max_tokens"] = self.max_tokens
            if response_format:
                payload["response_format"] = response_format
            reasoning_effort = resolve_reasoning_effort_for_model(
                self.model_name,
                getattr(self, "reasoning_effort", None),
                provider=provider or getattr(self, "provider", None),
            )
            if reasoning_effort:
                payload["reasoning_effort"] = reasoning_effort
                if is_openai_reasoning_model(self.model_name):
                    if "max_tokens" in payload:
                        payload["max_completion_tokens"] = payload.pop("max_tokens")
                    if reasoning_effort != "none" and payload.get("temperature") != 1.0:
                        payload.pop("temperature", None)
                elif (
                    is_claude_model(self.model_name)
                    and reasoning_effort != "none"
                    and payload.get("temperature") != 1.0
                ):
                    payload.pop("temperature", None)

            # Handle API key scenarios
            own_key = False
            if isinstance(self.api_key, dict):
                provider_str = (provider or "").strip().lower()
                if not provider_str:
                    # Saved credentials are only sent to the provider they
                    # were saved for, so one that can't be told is refused.
                    raise CustomModelCredentialError(PROVIDER_UNKNOWN)
                log_dropped_credential_fields(self.api_key, provider_str, "call_llm")
                payload["custom_llm_provider"] = provider_str
                # Only the caller's own credential fields are copied from the
                # saved dict; profile, endpoint and routing settings never
                # reach LiteLLM. A blank credential is refused rather than
                # left for LiteLLM to fill in from the environment.
                if provider_str in ("bedrock", "sagemaker"):
                    # AWS rows sign with their own keys; Bedrock also takes a
                    # saved {"key"} as its API key.
                    payload.update(aws_credential_kwargs(self.api_key, provider_str))
                    # A Bedrock API key needs its region; otherwise LiteLLM
                    # falls back on the environment's region and identity.
                    is_bedrock = provider_str == "bedrock"
                    has_key = is_bedrock and has_bedrock_api_key(payload)
                    if not (has_key or has_aws_credentials(payload)):
                        raise CustomModelCredentialError(AWS_CREDENTIALS_REQUIRED)
                elif provider_str.startswith("azure"):
                    # LiteLLM reads api_key, api_base and api_version, so
                    # camelCase or {"key"} rows are mapped onto them.
                    normalized = normalize_azure_custom_model_config(self.api_key)
                    saved = self.api_key
                    azure_fields = {
                        "api_key": saved.get("api_key")
                        or normalized["api_key"]
                        or saved.get("key"),
                        "api_base": saved.get("api_base") or normalized["api_base"],
                        "api_version": saved.get("api_version")
                        or saved.get("apiVersion"),
                        "azure_ad_token": literal_azure_ad_token(saved),
                    }
                    payload.update(
                        {field: value for field, value in azure_fields.items() if value}
                    )
                    if not is_filled_secret(payload.get("api_key")):
                        raise CustomModelCredentialError(API_KEY_REQUIRED)
                elif provider_str.startswith("vertex_ai"):
                    # Only a service account key; anything else would leave
                    # LiteLLM on the platform's Google identity.
                    creds = service_account_info(self.api_key)
                    if creds is None:
                        raise CustomModelCredentialError(VERTEX_CREDENTIALS_REQUIRED)
                    payload["vertex_credentials"] = json.dumps(creds)
                    location = vertex_location(
                        self.api_key
                    ) or ModelConfigs.get_vertex_location(
                        str(payload.get("model") or "")
                    )
                    if location:
                        payload["vertex_location"] = location
                else:
                    # OpenAI-style and every other provider: saved as
                    # {"key", "api_base"} or {"api_key", "api_base"}.
                    key_fields = api_key_kwargs(self.api_key)
                    if not is_filled_secret(key_fields.get("api_key")):
                        raise CustomModelCredentialError(API_KEY_REQUIRED)
                    payload.update(key_fields)

                # Last check on what LiteLLM receives, by the provider it
                # will use; a custom endpoint model never goes through here.
                check_litellm_payload_credentials(
                    payload, provider_str, org_credential=True
                )
                own_key = self._sends_callers_key()
                with guarded_litellm_client(
                    payload, provider=provider_str
                ) as client_kwargs:
                    response = litellm.completion(
                        **payload,
                        **client_kwargs,
                        num_retries=LITELLM_NUM_RETRIES,
                        retry_strategy=LITELLM_RETRY_STRATEGY,
                        drop_params=True,
                    )
            else:
                if is_filled_secret(self.api_key):
                    # A saved key goes only to the provider it was saved for
                    # (resolved from the saved credentials by the caller): the
                    # provider is pinned, an OpenAI-compatible model id is sent
                    # under "openai/", and a model name for another provider
                    # is refused. Calls without a saved key (the platform's
                    # own) are left as they were.
                    provider_str = (provider or "").strip().lower()
                    if not provider_str:
                        raise CustomModelCredentialError(PROVIDER_UNKNOWN)
                    if provider_str == "openai":
                        if not str(payload.get("model", "")).startswith("openai/"):
                            payload["model"] = f"openai/{payload.get('model', '')}"
                    else:
                        payload["custom_llm_provider"] = provider_str
                    check_litellm_payload_credentials(
                        {**payload, "api_key": self.api_key},
                        provider_str,
                        org_credential=True,
                    )
                    own_key = self._sends_callers_key()
                else:
                    check_litellm_payload_credentials(
                        {**payload, "api_key": self.api_key}, provider
                    )
                guarded_payload = {**payload, "api_key": self.api_key}
                with guarded_litellm_client(
                    guarded_payload, provider=provider
                ) as client_kwargs:
                    response = litellm.completion(
                        **payload,
                        **client_kwargs,
                        api_key=self.api_key,
                        num_retries=LITELLM_NUM_RETRIES,
                        retry_strategy=LITELLM_RETRY_STRATEGY,
                        drop_params=True,
                    )

            self._validate_judge_choice(response)
            self._record_call(response, own_key=own_key)
            if not response.choices:
                raise ValueError("Empty response from model")
            content = response.choices[0].message.content
            logger.info(
                "llm_call_complete",
                model=self.model_name,
                provider=provider,
                prompt_tokens=self.token_usage.get("prompt_tokens"),
                completion_tokens=self.token_usage.get("completion_tokens"),
                total_cost=self.cost.get("total_cost"),
                response_length=len(content) if content else 0,
            )
            return content if content is not None else ""
        except (EmptyCompletionError, ProviderRequestRefusalError):
            raise
        except Exception as e:
            if vertex_sign_in_failed(e):
                # A fixed message; Google's token endpoint reply is not shown.
                logger.error(
                    "llm_call_failed",
                    model=self.model_name,
                    provider=provider,
                    error_type=type(e).__name__,
                )
                raise ValueError(
                    f"LLM call failed ({self.model_name}): {VERTEX_SIGN_IN_FAILED}"
                ) from e
            # A failed Vertex token exchange never shows the token
            # endpoint's response body.
            token_exchange_msg = vertex_token_exchange_error(e)
            if token_exchange_msg is None and not isinstance(
                e, CustomModelCredentialError
            ):
                refusal = extract_provider_refusal(e)
                if refusal is not None:
                    status_code, sanitized_msg = refusal
                    logger.warning(
                        "llm_call_refused",
                        model=self.model_name,
                        provider=provider,
                        status_code=status_code,
                        error=sanitized_msg,
                        error_type=type(e).__name__,
                    )
                    raise ProviderRequestRefusalError(
                        sanitized_msg, status_code=status_code
                    ) from e

            # Walk the exception chain to find the provider error.
            # traceai_litellm can crash with TypeError/json errors that
            # mask the real provider error underneath.
            root_msg = str(e)
            current = e
            while current.__cause__ or current.__context__:
                current = current.__cause__ or current.__context__
                if not isinstance(current, (TypeError, KeyError)):
                    root_msg = str(current)
                    break
            # Strip any litellm references from user-facing message
            import re as _re

            root_msg = _re.sub(r"litellm\.\w+:\s*", "", root_msg)
            root_msg = _re.sub(r"litellm\.\w+", "", root_msg)
            logger.error(
                "llm_call_failed",
                model=self.model_name,
                provider=provider,
                error=root_msg,
                error_type=type(current).__name__,
                exc_info=True,
            )
            user_msg = token_exchange_msg or root_msg
            raise ValueError(f"LLM call failed ({self.model_name}): {user_msg}") from e
