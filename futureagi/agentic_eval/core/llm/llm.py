import asyncio
import base64
import json
import os
import re
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import copy
from functools import wraps
from types import SimpleNamespace
from typing import Any

import anthropic
import boto3
import litellm
import requests
import structlog
from anthropic import AnthropicBedrock, AsyncAnthropic, AsyncAnthropicBedrock
from clickhouse_driver import Client
from google import genai
from google.genai.types import HttpOptions
from openai import AsyncOpenAI, OpenAI

from agentic_eval.core.database.ch_vector import get_clickhouse_client_kwargs
from agentic_eval.core.llm.audio_utils import (
    preprocess_messages_for_provider,
)
from agentic_eval.core.llm.completion_result import EmptyCompletionError, require_choice
from agentic_eval.core.llm.provider_keys import (
    optional_provider_key,
    required_provider_key,
)
from agentic_eval.core.utils.functions import download_image_to_base64
from agentic_eval.core.utils.model_config import ModelConfig, ModelConfigs
from agentic_eval.core.utils.paid_dispatch import mark_paid_dispatch, track_paid_dispatch
from agentic_eval.core_evals.fi_utils.evals_result import BatchRunResult
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from model_hub.utils import call_websocket
from model_hub.utils.model_endpoints import (
    CustomModelConfigError,
    ModelConfigurationRefused,
    calls_endpoint_url,
    custom_endpoint_from_config,
    endpoint_call_error_message,
    guarded_completion,
    refuse_platform_values,
    refuse_vertex_call_without_a_service_account_key,
    vertex_config_is_not_a_service_account_key,
    whitelist_model_config,
    without_platform_identity_fields_at_any_depth,
)
from tfc.ee_stub import _ee_stub
from tfc.telemetry import wrap_for_thread
from tfc.utils.ssrf_guard import (
    ENDPOINT_ERROR_MESSAGES,
    EndpointBlocked,
    GuardedRequestError,
    endpoint_status_message,
    guarded_post,
)
from tfc.utils.storage import (
    download_audio_from_url,
    upload_image_to_s3,
)
from model_hub.utils.custom_model_credentials import PROVIDER_UNKNOWN, CustomModelCredentialError, log_dropped_credential_fields

logger = structlog.get_logger(__name__)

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
# As Run Prompt's custom model handler: some self-hosted models are slow.
CUSTOM_ENDPOINT_TIMEOUT_SECONDS = 300
# A model call's own arguments: a stored configuration never sets them.
_CALL_OWN_ARGUMENTS = frozenset(
    {
        "custom_llm_provider",
        "model",
        "messages",
        "temperature",
        "max_tokens",
        "response_format",
    }
)

# Type aliases
AudioInput = str | bytes
LogData = dict[str, Any]
Message = dict[str, Any]
Messages = list[Message]
Payload = dict[str, Any]


class CustomModelEndpointError(ValueError):
    """A call to a Settings -> AI Providers custom model (provider ``custom``)
    did not get an answer.

    ``reason`` is fixed text (``ENDPOINT_ERROR_MESSAGES``,
    ``endpoint_status_message`` or a ``CustomModelConfigError``), never the
    endpoint's own words, so ``str()`` is safe to show: which model, why, and
    where to fix it.
    """

    def __init__(self, model: str, reason: str, role: str = "model"):
        self.model = model
        self.reason = reason
        super().__init__(
            f"The {role} {model} could not be reached: {reason} "
            "Check Settings › AI Providers."
        )


# The refusal of a stored model configuration (not a key alone) on an entry
# point that cannot send one: the configuration may be valid, and only
# ``call_llm`` sends one. Value-free.
STORED_CONFIGURATION_REFUSED = (
    "This model configuration can't be used for this call yet."
)


class StoredConfigurationRefused(ModelConfigurationRefused):
    """A stored model configuration given to an entry point that sends a key
    alone. A ModelConfigurationRefused, so it is handled as one; ``str()`` is
    ``STORED_CONFIGURATION_REFUSED`` and nothing else."""

    def __init__(self):
        super(ModelConfigurationRefused, self).__init__(STORED_CONFIGURATION_REFUSED)


def find_custom_model_endpoint_error(exc: BaseException | None):
    """The CustomModelEndpointError in ``exc``'s chain (an evaluator re-raises
    it as the cause of its own error), or None."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, CustomModelEndpointError):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None


def _custom_endpoint_answer(body_text: str) -> tuple[str, dict | None]:
    """(answer, usage) of a custom endpoint's 2xx body: the assistant
    message of an OpenAI-compatible chat completion, the text of a
    text-generation body, else the body as it is (as Run Prompt reads it)."""
    try:
        body = json.loads(body_text)
    except (TypeError, ValueError):
        return body_text, None
    if isinstance(body, list) and body and isinstance(body[0], dict):
        body = body[0]
    if not isinstance(body, dict):
        return body_text, None
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else None
    choices = body.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, list):
                content = "".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
            return (content if isinstance(content, str) else ""), usage
        if isinstance(choices[0].get("text"), str):
            return choices[0]["text"], usage
    if isinstance(body.get("generated_text"), str):
        return body["generated_text"], usage
    return body_text, usage


_COST_KEYS = ("total_cost", "prompt_cost", "completion_cost")


def _response_cost(response: Any) -> float:
    """The cost the model library attached to ``response``, or 0."""
    hidden = getattr(response, "_hidden_params", None)
    if hidden and isinstance(hidden, dict):
        return hidden.get("response_cost", 0) or 0
    return 0.0


def log_to_clickhouse(log_data: LogData) -> None:
    """
    Log LLM usage data to ClickHouse database.

    Args:
        log_data: Dictionary containing log information including timestamp, model name,
                 service name, request/response bodies, token counts, and response time.

    Raises:
        Exception: If there's an error connecting to or writing to ClickHouse.
    """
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
            "LLMModelName": getattr(self, "answered_model", self.model_name),
            "ServiceName": getattr(self, "answered_provider", self.provider),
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

    # How a failed custom-endpoint call names the model to the user.
    endpoint_model_role = "model"
    is_judge = False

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
        *,
        is_judge: bool = False,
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
        self.history: list[Message] = []
        self.config = config or {}
        self.optimizer = optimizer
        self.api_key = api_key
        self.org_id = org_id
        self.workspace_id = workspace_id
        self.model_route = None
        if model_route is not None:
            self._bind_model_route(model_route)
            api_key = self.api_key
        # A key or configuration that holds a reference (such as
        # os.environ/... or oidc/...) instead of a literal value is refused
        # before any client is built or any call is made
        # (ModelConfigurationRefused).
        refuse_platform_values(self.api_key)
        self.is_judge = is_judge
        self.last_finish_reason: str | None = None

        # Initialize usage tracking
        self.cost = {
            "total_cost": 0,
            "prompt_cost": 0,
            "completion_cost": 0,
        }
        self.token_usage = {
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
        # The model and provider that answered the last completion on this
        # instance (_get_completion_content, sync or async): the requested
        # ones, or the final fallback model's when that answered instead.
        self.answered_model = self.model_name
        self.answered_provider = self.provider
        # A fallback model's tokens and their cost at that model's price
        # (_add_fallback_usage); _update_cost keeps them at that price.
        self._fallback_token_usage: dict[str, int] = {}
        self._fallback_cost: dict[str, float] = {}
        if self._managed_route_active():
            # One key: managed calls take their client from the gateway port
            # per call; no provider SDK client, deployment key or retained
            # gateway client is built (a key-less deployment can run them).
            self._init_managed_route_clients()
            return
        # Initialize the appropriate client
        self._init_client(api_key)

    # Set by a bounded caller (monotonic seconds); call_llm then makes one
    # attempt that cannot outlast it.
    request_deadline_monotonic: float | None = None

    def _deadline_call_arguments(self) -> dict[str, Any]:
        deadline = self.request_deadline_monotonic
        if deadline is None:
            return {}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request deadline exceeded")
        return {"timeout": remaining, "num_retries": 0}

    def _init_managed_route_clients(self) -> None:
        self.provider_api_keys = {}
        self.llm_client = None
        self.llm_client_async = None
        self._gateway_client = None
        self._async_gateway_client = None

    def _init_client(self, api_key: str | dict[str, Any] | None) -> None:
        """
        Initialize the appropriate LLM client based on the provider.

        Args:
            api_key: Optional API key to override environment variables.

        Raises:
            ValueError: If required environment variables are missing.
        """
        # A call made with a given key uses exactly that key: a key the
        # caller gave (or a BYOK route's credential, bound as ``api_key``)
        # comes before any environment variable. With no key, or a stored
        # configuration that no provider client takes, each entry is as
        # before.
        given_key = api_key if isinstance(api_key, str) and api_key else None

        def key_for(name: str) -> Any:
            return given_key or os.getenv(name) or api_key

        self.provider_api_keys = {
            "groq": key_for("GORQ_API_KEY"),
            "openai": key_for("OPENAI_API_KEY"),
            "anthropic": key_for("ANTHROPIC_API_KEY"),
            "openrouter": key_for("OPENROUTER_API_KEY"),
            "xai": key_for("XAI_API_KEY"),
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

        # Initialize provider-specific client
        if self.provider == "openai":
            openai_key = self.provider_api_keys.get("openai")
            self.llm_client = OpenAI(
                api_key=openai_key if isinstance(openai_key, str) else None
            )
            self.llm_client_async = AsyncOpenAI(
                api_key=openai_key if isinstance(openai_key, str) else None
            )
        elif self.provider == "anthropic":
            anthropic_key = self.provider_api_keys.get("anthropic")
            self.llm_client = anthropic.Client(
                api_key=anthropic_key if isinstance(anthropic_key, str) else None
            )  # type: ignore
            self.llm_client_async = AsyncAnthropic(
                api_key=anthropic_key if isinstance(anthropic_key, str) else None
            )
        elif self.provider == "openrouter":
            openrouter_key = self._endpoint_key(api_key, "OPENROUTER_API_KEY")
            # Left as None, not an SDK client, when no OpenRouter key is set.
            self.llm_client = self.llm_client_async = None  # type: ignore[assignment]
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
            xai_key = self._endpoint_key(api_key, "XAI_API_KEY")
            # Left as None, not an SDK client, when no xAI key is set; direct
            # requests check for it with _require_direct_client.
            self.llm_client = self.llm_client_async = None  # type: ignore[assignment]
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
            if not os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
                raise ValueError(
                    "GOOGLE_APPLICATION_CREDENTIALS environment variable must be set"
                )
            if not os.getenv("GOOGLE_CLOUD_PROJECT"):
                raise ValueError(
                    "GOOGLE_CLOUD_PROJECT environment variable must be set"
                )
            self.llm_client = genai.Client(http_options=HttpOptions(api_version="v1"))  # type: ignore
            self.llm_client_async = genai.Client(
                http_options=HttpOptions(api_version="v1")
            )  # type: ignore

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

    def _endpoint_key(self, api_key: Any, env_var: str) -> str | None:
        """Key for an OpenAI-compatible client on ``self.provider``'s endpoint.

        A string key from the caller wins, then ``env_var``, then the
        organization's AI Gateway BYOK key when ``self.org_id`` is set. A dict
        credential (a custom model's JSON, sent through litellm with its own
        api_base) is never used for this endpoint: with no env key, ``None`` is
        returned and no direct client is built. Any other missing key raises
        ``ValueError``.
        """
        if isinstance(api_key, dict):
            return optional_provider_key(
                None,
                env_var,
                provider=self.provider,
                organization_id=self.org_id,
                workspace_id=self.workspace_id,
            )
        return required_provider_key(
            self.provider,
            api_key,
            env_var,
            organization_id=self.org_id,
            workspace_id=self.workspace_id,
        )

    def _require_direct_client(self, attr: str) -> None:
        """Raise before a direct-client request when no client was built."""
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

    @staticmethod
    def _require_retained_gateway_access() -> None:
        """Deny before a retained gateway client sends a request.

        The gateway clients are acquired once in ``_init_client`` and kept on
        the instance, so the guarded factory is not re-entered per request.
        Re-check on every attempt so that removing the self-hosted license key
        stops managed-gateway egress from existing instances. Raises
        ``ManagedServiceError("NO_ENTERPRISE_LICENSE", ...)``; cloud (internal
        key) clients are unaffected.
        """
        from ee.usage.services.gateway_llm_client import require_gateway_access

        require_gateway_access()

    @staticmethod
    def _is_license_denial(exc: BaseException) -> bool:
        """Whether ``exc`` is the keyless denial, which must not be retried or
        turned into a provider fallback."""
        try:
            from ee.licensing.activation_client import ManagedServiceError
        except ImportError:
            return False
        return (
            isinstance(exc, ManagedServiceError) and exc.code == "NO_ENTERPRISE_LICENSE"
        )

    # One key: managed-route mode (model_hub.services.model_route). A managed
    # binding carries no provider key. Each call is admitted on its own and
    # sent once through the gateway managed client with the binding's
    # organization and workspace and its own request id
    # (managed_chat_completion); a refusal or failure is final: no retry on
    # litellm, on the deployment's keys or on a fallback model.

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
        self._update_token_usage(response)
        self._update_cost(response)
        content = response.choices[0].message.content
        return content if content is not None else ""

    def _refuse_fallback_on_managed_route(self) -> None:
        """No fallback model or provider ever runs for a managed route."""
        if self._managed_route_active():
            from model_hub.services.model_route import ManagedRouteCallFailed

            raise ManagedRouteCallFailed()

    # A call made with a given key uses exactly that key. The key is the
    # caller's ``api_key`` or a BYOK route's credential (bound as
    # ``api_key``); such a call skips the gateway (_try_gateway_completion),
    # so each model-library call is given the key itself, and no final
    # fallback model runs on the platform's own keys. A given key that the
    # call could not use as given is refused before any call
    # (_given_key_arguments). A call with no key runs as before.

    def _given_key(self) -> str | dict[str, Any] | None:
        """The key this LLM was given, or None. The same test that keeps a
        call with a key off the gateway."""
        return getattr(self, "api_key", None) or None

    def _given_key_arguments(self, model: object | None = None) -> dict[str, Any]:
        """What a model-library call is given so that it uses the given key:
        ``{"api_key": <the key>}``; nothing when no key was given. Unless
        ``model`` goes by the managed transport, which takes no key, two
        given keys are refused before any call:

        - a stored configuration (not a key alone), with
          StoredConfigurationRefused: only ``call_llm`` sends one;
        - a key alone for a model the model library sends to Vertex AI, with
          the check ``call_llm`` runs (ModelConfigurationRefused): the
          library ignores the key there and signs in with the deployment's
          own Google credentials.

        A call with no key is never refused here. Kept out of the payload,
        which is logged."""
        key = self._given_key()
        if key is None:
            return {}
        if self._requires_managed_transport(model):
            return {"api_key": key} if isinstance(key, str) else {}
        if not isinstance(key, str):
            raise StoredConfigurationRefused()
        refuse_vertex_call_without_a_service_account_key(
            self.provider, {"model": model or self.model_name}
        )
        return {"api_key": key}

    def _refuse_fallback_on_given_key(self) -> None:
        """No final fallback model runs for a call made with a given key; the
        call fails with the error the final fallback raises when no model
        answers (the last error is its context)."""
        if self._given_key() is not None:
            logger.warning(
                "final_fallback_skipped_for_given_key", model=self.model_name
            )
            raise ValueError("FAILED_TO_PROCESS_EVALUATION")

    def _try_gateway_completion(
        self,
        payload: dict,
        tools: list | None = None,
        deadline_monotonic: float | None = None,
    ) -> Any | None:
        """Attempt completion via the Agentcc gateway. Returns response or None on failure."""
        if self._managed_route_active():
            # Managed route: the response, or a refusal; never None.
            return self._managed_route_completion(
                payload, tools=tools, deadline_monotonic=deadline_monotonic
            )
        if deadline_monotonic is not None and self._requires_managed_transport(
            payload.get("model")
        ):
            # The managed transport currently owns a separate 300s request
            # timeout. A bounded caller must get an explicit refusal instead
            # of entering that path under a wall it cannot enforce.
            raise TimeoutError(
                "bounded tool completion is unavailable for managed transport"
            )
        managed_response = self._try_managed_ai_completion(payload, tools=tools)
        if managed_response is not None:
            return managed_response

        if not getattr(self, "_gateway_client", None):
            return None
        if getattr(self, "api_key", None):
            return None

        extra_headers = {}
        if getattr(self, "org_id", None):
            extra_headers["X-Org-Id"] = self.org_id
        kwargs = self._build_gateway_request_kwargs(
            payload=payload,
            extra_headers=extra_headers or None,
        )
        if tools:
            kwargs["tools"] = tools

        for attempt in range(self.GATEWAY_MAX_ATTEMPTS):
            # Before every send and outside the retry handler, so the denial
            # propagates instead of being logged as a failed attempt.
            self._require_retained_gateway_access()
            try:
                gateway_client = self._gateway_client
                if deadline_monotonic is not None:
                    remaining = deadline_monotonic - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("tool completion deadline exceeded")
                    # The shared deadline is more important than the gateway
                    # client's default retry policy. Keep retries in this loop,
                    # where every attempt is charged against the same wall.
                    if callable(getattr(gateway_client, "with_options", None)):
                        gateway_client = gateway_client.with_options(
                            timeout=remaining,
                            max_retries=0,
                        )
                    else:
                        kwargs["timeout"] = remaining
                return gateway_client.chat.completions.create(**kwargs)
            except Exception as gw_err:
                # The SDK re-checks the license key before each of its own
                # retries; a denial from inside the call is final too.
                if self._is_license_denial(gw_err):
                    raise
                logger.warning(
                    "gateway_attempt_failed",
                    error=str(gw_err),
                    model=payload.get("model", self.model_name),
                    attempt=attempt + 1,
                    max_attempts=self.GATEWAY_MAX_ATTEMPTS,
                )
                if attempt < self.GATEWAY_MAX_ATTEMPTS - 1:
                    delay = self.GATEWAY_RETRY_BACKOFF[attempt]
                    if deadline_monotonic is not None:
                        remaining = deadline_monotonic - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError(
                                "tool completion deadline exceeded"
                            ) from gw_err
                        delay = min(delay, remaining)
                    time.sleep(delay)
        return None

    def _try_managed_ai_completion(
        self, payload: dict, tools: list | None = None
    ) -> Any | None:
        model = payload.get("model", self.model_name)
        if not self._requires_managed_transport(model):
            return None

        from ee.licensing.managed_ai import chat_completion

        managed_payload = dict(payload)
        if tools:
            managed_payload["tools"] = tools
        response = chat_completion(managed_payload)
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
        self, payload: dict, tools: list | None = None
    ) -> Any | None:
        """Async version: attempt completion via Agentcc gateway."""
        if self._managed_route_active():
            return await self._managed_route_completion_async(payload, tools=tools)
        managed_response = await self._try_managed_ai_completion_async(
            payload, tools=tools
        )
        if managed_response is not None:
            return managed_response

        if not getattr(self, "_async_gateway_client", None):
            return None
        if getattr(self, "api_key", None):
            return None

        extra_headers = {}
        if getattr(self, "org_id", None):
            extra_headers["X-Org-Id"] = self.org_id
        kwargs = self._build_gateway_request_kwargs(
            payload=payload,
            extra_headers=extra_headers or None,
        )
        if tools:
            kwargs["tools"] = tools

        for attempt in range(self.GATEWAY_MAX_ATTEMPTS):
            # Before every send and outside the retry handler (see sync path).
            self._require_retained_gateway_access()
            try:
                return await self._async_gateway_client.chat.completions.create(
                    **kwargs
                )
            except Exception as gw_err:
                if self._is_license_denial(gw_err):
                    raise
                logger.warning(
                    "async_gateway_attempt_failed",
                    error=str(gw_err),
                    model=payload.get("model", self.model_name),
                    attempt=attempt + 1,
                    max_attempts=self.GATEWAY_MAX_ATTEMPTS,
                )
                if attempt < self.GATEWAY_MAX_ATTEMPTS - 1:
                    await asyncio.sleep(self.GATEWAY_RETRY_BACKOFF[attempt])
        return None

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

    def _update_token_usage(self, response: Any) -> None:
        """
        Update token usage statistics from the response.

        Args:
            response: The completion response containing usage information.
        """
        if hasattr(response, "usage") and response.usage:
            self.token_usage.update(
                {
                    "total_tokens": self.token_usage["total_tokens"]
                    + (response.usage.total_tokens or 0),
                    "prompt_tokens": self.token_usage["prompt_tokens"]
                    + (response.usage.prompt_tokens or 0),
                    "completion_tokens": self.token_usage["completion_tokens"]
                    + (response.usage.completion_tokens or 0),
                }
            )
            # Track cache tokens if available (Anthropic/Bedrock prompt caching)
            cache_create = (
                getattr(response.usage, "cache_creation_input_tokens", 0) or 0
            )
            cache_read = getattr(response.usage, "cache_read_input_tokens", 0) or 0
            if cache_create or cache_read:
                self.token_usage["cache_creation_input_tokens"] = (
                    self.token_usage.get("cache_creation_input_tokens", 0)
                    + cache_create
                )
                self.token_usage["cache_read_input_tokens"] = (
                    self.token_usage.get("cache_read_input_tokens", 0) + cache_read
                )

    def _update_cost(self, response: Any = None) -> None:
        """
        Update cost statistics.

        Tokens a fallback model answered with were priced at that model's
        price when they arrived (``_add_fallback_usage``): they are left out
        of this model's tokens and their cost is added back.
        """
        fallback_usage = getattr(self, "_fallback_token_usage", None)
        token_usage = self.token_usage
        if fallback_usage:
            token_usage = {
                key: max(value - fallback_usage.get(key, 0), 0)
                for key, value in self.token_usage.items()
            }
        catalog = calculate_total_cost(self.model_name, token_usage)
        if fallback_usage:
            fallback_cost = getattr(self, "_fallback_cost", None) or {}
            catalog = {
                **catalog,
                **{
                    key: (catalog.get(key) or 0) + fallback_cost.get(key, 0)
                    for key in _COST_KEYS
                },
            }

        if catalog.get("pricing_source") != "default":
            self.cost.update(catalog)
            return

        response_cost = _response_cost(response)
        if response_cost > 0:
            self.cost["total_cost"] = self.cost.get("total_cost", 0) + response_cost
        else:
            self.cost.update(catalog)

    def _add_fallback_usage(self, response: Any, model_name: str) -> None:
        """Count a fallback model's tokens and price them at ``model_name``'s
        price, as ``_update_cost`` prices this model's. They are kept apart,
        so they keep that price whatever this LLM answers next."""
        before = dict(self.token_usage)
        self._update_token_usage(response)
        usage = {
            key: value - before.get(key, 0)
            for key, value in self.token_usage.items()
            if value != before.get(key, 0)
        }
        if not usage:
            return
        catalog = calculate_total_cost(model_name, usage)
        response_cost = _response_cost(response)
        if catalog.get("pricing_source") == "default" and response_cost > 0:
            cost = {"total_cost": response_cost}
        else:
            cost = {key: catalog.get(key) or 0 for key in _COST_KEYS}

        fallback_usage = getattr(self, "_fallback_token_usage", None) or {}
        for key, value in usage.items():
            fallback_usage[key] = fallback_usage.get(key, 0) + value
        self._fallback_token_usage = fallback_usage
        fallback_cost = getattr(self, "_fallback_cost", None) or {}
        for key, value in cost.items():
            fallback_cost[key] = fallback_cost.get(key, 0) + value
            self.cost[key] = self.cost.get(key, 0) + value
        self._fallback_cost = fallback_cost
        self.cost.setdefault("pricing_source", catalog.get("pricing_source"))

    def _fallback_answer(self, response: Any, cfg: ModelConfig) -> str:
        """The content of a final fallback model's ``response``. Its tokens
        are priced at that model's price, and that model is recorded as the
        one that answered."""
        self._validate_judge_choice(response)
        self._add_fallback_usage(response, cfg.model_name)
        if not response.choices:
            raise ValueError("Empty response from model")
        self.answered_model = cfg.model_name
        self.answered_provider = cfg.provider
        content = response.choices[0].message.content
        return content if content is not None else ""

    def as_judge(self) -> "LLM":
        """Share clients and usage counters without changing the caller's policy."""
        if self.is_judge:
            return self
        judge = copy(self)
        judge.is_judge = True
        return judge

    def _validate_judge_choice(self, response: Any) -> None:
        if self.is_judge:
            require_choice(response)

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
        # The requested model answers unless a final fallback model does
        # (_handle_final_fallback).
        self.answered_model = model or self.model_name
        self.answered_provider = self.provider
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

        if self._managed_route_active():
            # One key: one gateway call; a refusal or failure is final.
            return self._managed_route_content(self._managed_route_completion(payload))

        # A call made with a given key uses exactly that key; resolved before
        # the first attempt, so a refusal is not retried.
        key_arguments = self._given_key_arguments(payload.get("model"))

        for attempt in range(MAX_RETRIES):
            try:
                if self.provider == "vertex_ai":
                    payload.pop("max_tokens", None)

                litellm.set_verbose = False
                managed_transport = self._requires_managed_transport(
                    payload.get("model")
                )

                # Handle different providers
                if self.provider == "vllm" and not managed_transport:
                    vllm_result = self._handle_vllm_completion(payload)
                    return str(vllm_result)
                elif self.provider == "protect" and not managed_transport:
                    protect_result = self._handle_protect_completion(payload)
                    # Return the full protect_result dict for DeterministicEvaluator
                    return protect_result
                elif self.provider == "protect_flash" and not managed_transport:
                    protect_flash_result = self._handle_protect_flash_completion(
                        payload
                    )
                    return protect_flash_result
                elif self.provider == "xai":
                    # For XAI, use OpenAI client directly instead of litellm
                    mark_paid_dispatch()
                    response = self.llm_client.chat.completions.create(
                        model=self.model_name,
                        messages=messages,  # type: ignore[arg-type]
                        max_tokens=self.max_tokens,
                        temperature=self.temperature,
                    )
                    self._set_last_finish_reason_from_response(response)
                    self._validate_judge_choice(response)
                    self._update_token_usage(response)
                    self._update_cost(response)
                    if not response.choices:
                        raise ValueError("Empty response from model")
                    content = response.choices[0].message.content
                    return content if content is not None else ""

                # Default litellm handling for all other providers
                else:
                    gw_response = self._try_gateway_completion(payload)
                    if gw_response is not None:
                        self._set_last_finish_reason_from_response(gw_response)
                        self._validate_judge_choice(gw_response)
                        self._update_token_usage(gw_response)
                        self._update_cost(gw_response)
                        if not gw_response.choices:
                            raise ValueError("Empty response from model")
                        content = gw_response.choices[0].message.content
                        return content if content is not None else ""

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

                    mark_paid_dispatch()
                    response = litellm.completion(
                        **payload,
                        **key_arguments,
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
                        empty_verdict = self.is_judge and not response_content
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
                    self._update_token_usage(response)
                    self._update_cost(response)
                    if streaming:
                        return response_content or ""
                    if not response.choices:
                        raise ValueError("Empty response from model")
                    content = response.choices[0].message.content
                    return content if content is not None else ""

            except EmptyCompletionError:
                raise
            except Exception as e:
                if self._requires_managed_transport(
                    payload.get("model")
                ) or self._is_license_denial(e):
                    raise
                logger.exception(
                    f"{self.provider} API error: {str(e)}",
                    attempt=attempt,
                    payload={**payload, "messages": "[REDACTED]"},
                )

                if self._should_try_alternate_format(
                    e, attempt, tried_alternate_format
                ):
                    messages = self._try_alternate_image_format(messages)
                    payload["messages"] = messages
                    tried_alternate_format = True
                    continue

                if attempt == MAX_RETRIES - 1:
                    return self._handle_final_fallback(messages, payload)

                time.sleep(RETRY_DELAY)

        raise ValueError("FAILED_TO_PROCESS_EVALUATION")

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
            self._update_token_usage(response)
            self._update_cost(response)
            return response

        # A call made with a given key uses exactly that key (see
        # _get_completion_content); this entry point has no final fallback.
        key_arguments = self._given_key_arguments(payload.get("model"))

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
                    self._update_token_usage(gw_response)
                    self._update_cost(gw_response)
                    if not gw_response.choices:
                        raise ValueError("Empty response from gateway")
                    return gw_response

                remaining = remaining_timeout()
                response = litellm.completion(
                    **payload,
                    **key_arguments,
                    **({"timeout": remaining} if remaining is not None else {}),
                    num_retries=(0 if remaining is not None else LITELLM_NUM_RETRIES),
                    retry_strategy=LITELLM_RETRY_STRATEGY,
                )

                self._set_last_finish_reason_from_response(response)
                self._update_token_usage(response)
                self._update_cost(response)

                if not response.choices:
                    raise ValueError("Empty response from model")

                return response

            except Exception as e:
                if deadline_monotonic is not None and isinstance(e, TimeoutError):
                    raise
                if self._is_license_denial(e):
                    raise
                logger.exception(
                    f"{self.provider} API error (tool completion): {str(e)}",
                    attempt=attempt,
                    payload={**payload, "messages": "[REDACTED]"},
                )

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
        # The requested model answers unless a final fallback model does
        # (_handle_final_fallback_async).
        self.answered_model = model or self.model_name
        self.answered_provider = self.provider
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
            response = await self._managed_route_completion_async(payload)
            return self._managed_route_content(response)

        # A call made with a given key uses exactly that key (see
        # _get_completion_content).
        key_arguments = self._given_key_arguments(payload.get("model"))

        for attempt in range(MAX_RETRIES):
            try:
                if self.provider == "vertex_ai":
                    payload.pop("max_tokens", None)

                litellm.set_verbose = False
                managed_transport = self._requires_managed_transport(
                    payload.get("model")
                )

                # Handle different providers
                if self.provider == "vllm" and not managed_transport:
                    vllm_result = self._handle_vllm_completion(payload)
                    return str(vllm_result)
                elif self.provider == "protect" and not managed_transport:
                    protect_result = self._handle_protect_completion(payload)
                    return protect_result
                elif self.provider == "protect_flash" and not managed_transport:
                    protect_flash_result = self._handle_protect_flash_completion(
                        payload
                    )
                    return protect_flash_result
                elif self.provider == "xai":
                    # For XAI, use OpenAI client directly instead of litellm
                    response = await self.llm_client_async.chat.completions.create(
                        model=self.model_name,
                        messages=messages,  # type: ignore[arg-type]
                        max_tokens=self.max_tokens,
                        temperature=self.temperature,
                    )
                    self._validate_judge_choice(response)
                    self._update_token_usage(response)
                    self._update_cost(response)
                    if not response.choices:
                        raise ValueError("Empty response from model")
                    content = response.choices[0].message.content
                    return content if content is not None else ""

                # Default litellm handling for all other providers
                else:
                    # Managed models must use the gateway even when the caller
                    # requested incremental WebSocket streaming.
                    if managed_transport or not (streaming and ws_manager):
                        gw_response = await self._try_gateway_completion_async(payload)
                        if gw_response is not None:
                            self._validate_judge_choice(gw_response)
                            self._update_token_usage(gw_response)
                            self._update_cost(gw_response)
                            if not gw_response.choices:
                                raise ValueError("Empty response from model")
                            content = gw_response.choices[0].message.content
                            return content if content is not None else ""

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

                    response = await litellm.acompletion(
                        **payload,
                        **key_arguments,
                        drop_params=True,
                        timeout=LITELLM_REQUEST_TIMEOUT,
                        num_retries=LITELLM_NUM_RETRIES,
                        retry_strategy=LITELLM_RETRY_STRATEGY,
                    )
                    if streaming and ws_manager:
                        response_content = ""
                        chunk_pos = 0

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
                        chunk = None
                        async for chunk in response:
                            try:
                                if chunk.choices and chunk.choices[0].delta:
                                    if chunk.choices[0].delta.content:
                                        chunk_message = chunk.choices[0].delta.content
                                        if chunk_message:
                                            response_content += chunk_message
                                            chunk_pos = i

                                            # Check if streaming is stopped (for improve_prompt)
                                            if type in ("improve_id", "improve_prompt"):
                                                if await ws_manager.is_improve_prompt_stopped(
                                                    uuid or ""
                                                ):
                                                    await ws_manager.send_improve_prompt_activity_message(
                                                        improve_id=uuid or "",
                                                        current_activity=current_activity
                                                        or "",
                                                        status="stopped",
                                                        chunk=response_content,
                                                        chunk_pos=chunk_pos,
                                                    )
                                                    return response_content
                                            elif type in (
                                                "generation_id",
                                                "generate_prompt",
                                            ):
                                                if await ws_manager.is_generate_prompt_stopped(
                                                    uuid or ""
                                                ):
                                                    await ws_manager.send_generate_prompt_activity_message(
                                                        generation_id=uuid or "",
                                                        current_activity=current_activity
                                                        or "",
                                                        status="stopped",
                                                        chunk=response_content,
                                                        chunk_pos=chunk_pos,
                                                    )
                                                    return response_content

                                            # Send chunk via ws_manager
                                            if type in ("improve_id", "improve_prompt"):
                                                await ws_manager.send_improve_prompt_activity_message(
                                                    improve_id=uuid or "",
                                                    current_activity=current_activity
                                                    or "",
                                                    status="running",
                                                    chunk=chunk_message,
                                                    chunk_pos=chunk_pos,
                                                )
                                            elif type in (
                                                "generation_id",
                                                "generate_prompt",
                                            ):
                                                await ws_manager.send_generate_prompt_activity_message(
                                                    generation_id=uuid or "",
                                                    current_activity=current_activity
                                                    or "",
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
                                                await ws_manager._send_to_channel(
                                                    message
                                                )
                            except Exception as e:
                                logger.exception(
                                    f"An error occurred during streaming: {str(e)}"
                                )
                                raise e
                            finally:
                                i += 1

                        empty_verdict = self.is_judge and not response_content
                        status = "error" if empty_verdict else "completed"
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
                        if chunk is None:
                            return ""

                        self._update_token_usage(chunk)
                        self._update_cost()
                        return response_content or ""

                    self._validate_judge_choice(response)
                    self._update_token_usage(response)
                    self._update_cost(response)
                    if not response.choices:
                        raise ValueError("Empty response from model")
                    content = response.choices[0].message.content
                    return content if content is not None else ""

            except EmptyCompletionError:
                raise
            except Exception as e:
                if self._requires_managed_transport(
                    payload.get("model")
                ) or self._is_license_denial(e):
                    raise
                logger.exception(
                    "API error",
                    provider=self.provider,
                    error=str(e),
                    attempt=attempt,
                    payload={**payload, "messages": "[REDACTED]"},
                )

                if self._should_try_alternate_format(
                    e, attempt, tried_alternate_format
                ):
                    messages = self._try_alternate_image_format(messages)
                    payload["messages"] = messages
                    tried_alternate_format = True
                    continue

                if attempt == MAX_RETRIES - 1:
                    return await self._handle_final_fallback_async(messages, payload)

                await asyncio.sleep(RETRY_DELAY)

        raise ValueError("FAILED_TO_PROCESS_EVALUATION")

    async def _handle_final_fallback_async(
        self, messages: Messages, payload: Payload
    ) -> str:
        """Async version of final fallback handling."""
        self._refuse_fallback_on_managed_route()
        self._refuse_fallback_on_given_key()
        payload = dict(payload)
        payload["drop_params"] = True
        payload.pop("max_output_tokens", None)
        payload.pop("thinking", None)
        original_max_tokens = payload.get("max_tokens")

        vertex_cfg = ModelConfigs.VERTEX_GEMINI_3_7_FLASH
        openai_cfg = ModelConfigs.OPENAI_GPT_5_1

        base_messages = payload.get("messages", messages)

        try:
            logger.info(f"Final fallback: attempting {vertex_cfg.model_name}")
            vertex_payload = dict(payload)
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
            response = await litellm.acompletion(
                **vertex_payload,
                num_retries=LITELLM_NUM_RETRIES,
                retry_strategy=LITELLM_RETRY_STRATEGY,
            )
            return self._fallback_answer(response, vertex_cfg)
        except EmptyCompletionError:
            raise
        except Exception as vertex_error:
            logger.exception(
                f"Vertex fallback error: {str(vertex_error)}",
                payload={**payload, "messages": "[REDACTED]"},
            )

        try:
            logger.info("Final fallback: attempting OpenAI GPT-5.1")
            openai_payload = dict(payload)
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
            response = await litellm.acompletion(
                **openai_payload,
                num_retries=LITELLM_NUM_RETRIES,
                retry_strategy=LITELLM_RETRY_STRATEGY,
            )
            return self._fallback_answer(response, openai_cfg)
        except EmptyCompletionError:
            raise
        except Exception as openai_error:
            logger.exception(f"OpenAI fallback error: {str(openai_error)}")
            logger.error("Max retries reached for all APIs")
            raise ValueError("FAILED_TO_PROCESS_EVALUATION") from openai_error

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

        payload = {
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": _max_tokens,
            "model": _model,
        }

        if response_format:
            payload["response_format"] = response_format

        if drop_params is True:
            payload["drop_params"] = True

        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort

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

        try:
            mark_paid_dispatch()
            resp = requests.post(
                url,
                headers=headers,
                json=req,
                timeout=(10, 60),  # connect=10s, read=60s
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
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

            if not content:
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
                        timeout=(10, 60),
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

        mark_paid_dispatch()
        response = requests.post(
            f"{self.server_url}/v1/completions", json=vllm_payload, timeout=30
        )

        if response.status_code == 200:
            result = response.json()
            choices = result.get("choices")
            if self.is_judge and (not choices or not (choices[0] or {}).get("text")):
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
        self._refuse_fallback_on_managed_route()
        self._refuse_fallback_on_given_key()
        payload = dict(payload)
        payload["drop_params"] = True
        payload.pop("max_output_tokens", None)
        payload.pop("thinking", None)
        original_max_tokens = payload.get("max_tokens")

        vertex_cfg = ModelConfigs.VERTEX_GEMINI_3_7_FLASH
        openai_cfg = ModelConfigs.OPENAI_GPT_5_1

        base_messages = payload.get("messages", messages)

        try:
            logger.info(f"Final fallback: attempting {vertex_cfg.model_name}")
            vertex_payload = dict(payload)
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
            mark_paid_dispatch()
            response = litellm.completion(
                **vertex_payload,
                num_retries=LITELLM_NUM_RETRIES,
                retry_strategy=LITELLM_RETRY_STRATEGY,
            )
            return self._fallback_answer(response, vertex_cfg)
        except EmptyCompletionError:
            raise
        except Exception as vertex_error:
            logger.exception(
                f"Vertex fallback error: {str(vertex_error)}",
                payload={**payload, "messages": "[REDACTED]"},
            )

        try:
            logger.info("Final fallback: attempting OpenAI GPT-5.1")
            openai_payload = dict(payload)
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
            mark_paid_dispatch()
            response = litellm.completion(
                **openai_payload,
                num_retries=LITELLM_NUM_RETRIES,
                retry_strategy=LITELLM_RETRY_STRATEGY,
            )
            return self._fallback_answer(response, openai_cfg)
        except EmptyCompletionError:
            raise
        except Exception as openai_error:
            logger.exception(f"OpenAI fallback error: {str(openai_error)}")
            logger.error("Max retries reached for all APIs")
            raise ValueError("FAILED_TO_PROCESS_EVALUATION") from openai_error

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
        if getattr(type(self), "paid_call_started", None) is False:
            self.paid_call_started = False
        with track_paid_dispatch(self):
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
        try:
            logger.info("Starting audio transcription")
            audio_bytes = self._process_audio_input(audio_input)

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
                audio_bytes_from_url = download_audio_from_url(audio_input)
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
                except Exception as ex:
                    raise ValueError(
                        "Audio input is not a valid file path, URL, or Base64 encoded audio string"
                    ) from ex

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
        mark_paid_dispatch()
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
        # OPENAI_API_KEY comes first, as before; the "openai" slot is the
        # fallback (the caller's key only when this instance is for OpenAI).
        openai_api_key = required_provider_key(
            "openai",
            getattr(self, "provider_api_keys", {}).get("openai"),
            "OPENAI_API_KEY",
        )

        openai_client = OpenAI(api_key=openai_api_key)
        mark_paid_dispatch()
        response = openai_client.audio.transcriptions.create(
            model="whisper-1", file=("audio.wav", audio_bytes)
        )
        return response.text

    def _post_custom_endpoint(self, url: str, headers: dict, payload: dict) -> Any:
        """One guarded POST; CustomModelEndpointError when it fails."""
        try:
            return guarded_post(
                url,
                json=payload,
                headers=headers,
                timeout=CUSTOM_ENDPOINT_TIMEOUT_SECONDS,
            )
        except (EndpointBlocked, GuardedRequestError) as e:
            # Value-free: the category, never the URL, address or headers.
            logger.warning(
                "custom_endpoint_call_failed",
                model=self.model_name,
                category=e.category,
            )
            reason = str(e)
        except Exception as e:
            logger.warning(
                "custom_endpoint_call_failed",
                model=self.model_name,
                error_type=type(e).__name__,
            )
            reason = ENDPOINT_ERROR_MESSAGES["failed"]
        raise CustomModelEndpointError(
            self.model_name, reason, role=self.endpoint_model_role
        )

    def _custom_endpoint_completion(
        self, prompt: Messages, response_format: dict | None = None
    ) -> str:
        """
        Call a Settings -> AI Providers custom model (provider ``custom``) the
        way Run Prompt's CustomModelHandler does: the OpenAI-compatible chat
        body POSTed with ``guarded_post`` to the stored chat-completions URL
        (``api_base``; ``endpoint_url`` on older rows) with the stored headers.
        No max_tokens, as for any stored key on the litellm path below.

        Returns the assistant message text (a body in another shape as it is).
        A refused ``response_format`` (HTTP 400) is asked once more without
        it; the prompt itself asks for JSON. Any failure is a
        CustomModelEndpointError with fixed text.
        """
        role = self.endpoint_model_role
        try:
            url, headers = custom_endpoint_from_config(self.api_key)
        except CustomModelConfigError as e:
            raise CustomModelEndpointError(self.model_name, str(e), role=role) from None

        payload = {
            "model": self.model_name,
            "messages": prompt,
            "temperature": self.temperature,
            "stream": False,
        }
        if response_format:
            payload["response_format"] = response_format
        logger.info(
            "llm_call_routing",
            route="custom_endpoint",
            model=self.model_name,
        )
        response = self._post_custom_endpoint(url, headers, payload)
        if response.status_code == 400 and "response_format" in payload:
            payload.pop("response_format")
            response = self._post_custom_endpoint(url, headers, payload)
        if response.status_code >= 400:
            logger.warning(
                "custom_endpoint_error_status",
                model=self.model_name,
                status_code=response.status_code,
            )
            raise CustomModelEndpointError(
                self.model_name,
                endpoint_status_message(response.status_code),
                role=role,
            )

        content, usage = _custom_endpoint_answer(response.text)
        if usage:
            counts = {
                key: usage.get(key)
                for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            }
            if all(
                isinstance(value, int) and not isinstance(value, bool)
                for value in counts.values()
            ):
                self._update_token_usage(
                    SimpleNamespace(usage=SimpleNamespace(**counts))
                )
        logger.info(
            "llm_call_complete",
            model=self.model_name,
            route="custom_endpoint",
            prompt_tokens=self.token_usage.get("prompt_tokens"),
            completion_tokens=self.token_usage.get("completion_tokens"),
            response_length=len(content),
        )
        return content

    def _call_llm_through_gateway(
        self,
        prompt: Messages,
        response_format: dict | None = None,
        *,
        managed_transport: bool,
    ) -> str | None:
        """The platform gateway's answer to ``prompt``; None when the call is
        to fall back to the model library (no gateway here, or the gateway
        call failed). A managed model's failure, and a license denial, are
        raised instead. For ``call_llm`` and the platform's own helper
        (``agentic_eval.core.llm.platform_model``)."""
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
                gateway_kwargs = {
                    "model": self.model_name,
                    "messages": prompt,
                    "temperature": self.temperature,
                    "max_tokens": self.max_tokens,
                }
                if response_format:
                    gateway_kwargs["response_format"] = response_format
                response = gateway.chat.completions.create(**gateway_kwargs)
                self._validate_judge_choice(response)
                self._update_token_usage(response)
                self._update_cost(response)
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
        except EmptyCompletionError:
            raise
        except ImportError:
            if managed_transport:
                raise
        except Exception as e:
            # A license key removed during the call ends it with
            # NO_ENTERPRISE_LICENSE; it is not a reason to fall back.
            if managed_transport or self._is_license_denial(e):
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
        )

        # Refuse raw platform/Google credentials first, then check only the
        # configuration the selected provider actually consumes. Keep these
        # typed refusals outside the generic provider-error wrapper and ahead
        # of every gateway/provider dispatch. Non-dict platform callers and
        # managed route bindings are unchanged.
        stored_configuration = getattr(self, "api_key", None)
        if isinstance(stored_configuration, dict):
            from model_hub.utils.azure_endpoints import (
                normalize_azure_custom_model_config,
            )
            from model_hub.utils.model_endpoints import (
                refuse_google_credential_other_than_a_service_account_key,
            )
            from model_hub.utils.model_key import refuse_model_without_its_own_key

            provider_str = provider or ""
            refuse_platform_values(stored_configuration)
            refuse_google_credential_other_than_a_service_account_key(
                provider_str, stored_configuration
            )
            if vertex_config_is_not_a_service_account_key(
                provider_str, stored_configuration
            ):
                raise ModelConfigurationRefused()
            stored = without_platform_identity_fields_at_any_depth(
                whitelist_model_config(provider_str, stored_configuration)
            )
            stored = {
                name: value
                for name, value in stored.items()
                if name not in _CALL_OWN_ARGUMENTS
            }
            # A keyed spelling with no dispatch branch cannot use a field
            # that no branch sends (for example openai/some-model).
            if provider_str not in (
                "openai",
                "bedrock",
                "sagemaker",
            ) and not provider_str.startswith("azure"):
                refuse_model_without_its_own_key(provider_str, {})
            refuse_model_without_its_own_key(provider_str, stored)
            if provider_str in ("bedrock", "sagemaker") or provider_str.startswith(
                "azure"
            ):
                # The key-only branch is selected by presence, never by an
                # OR with an alternate alias. Send that same value as api_key.
                if "key" in stored:
                    stored = {**stored, "api_key": stored["key"]}
                    stored.pop("key")
                if provider_str == "azure":
                    stored = normalize_azure_custom_model_config(stored)

        if self._managed_route_active():
            # One key: one admitted gateway call (its own admission and
            # request id) with the binding's identity; a refusal or failure
            # is final (no litellm, no provider or deployment key).
            managed_payload = {
                "model": self.model_name,
                "messages": prompt,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
            }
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
            content = self._call_llm_through_gateway(
                prompt, response_format, managed_transport=managed_transport
            )
            if content is not None:
                return content

        # A Settings -> AI Providers custom model (provider "custom") is
        # called at its own endpoint, as Run Prompt calls it; litellm is given
        # neither its URL nor its headers.
        if provider == "custom" and isinstance(self.api_key, dict):
            return self._custom_endpoint_completion(prompt, response_format)

        # Fallback: existing litellm path
        # Set when the payload carries a tenant base URL (an openai/azure
        # custom model): its errors then reach the tenant, and the log, as
        # generic categorised text.
        endpoint_call = False
        try:
            payload = {
                "model": self.model_name,
                "messages": prompt,
                "temperature": self.temperature,
            }
            if not getattr(self, "api_key", None):
                payload["max_tokens"] = self.max_tokens
            if response_format:
                payload["response_format"] = response_format

            # Handle API key scenarios
            if isinstance(self.api_key, dict):
                provider_str = provider or ""
                if not provider_str.strip():
                    # Saved credentials are only sent to the provider they
                    # were saved for, so one that can't be told is refused.
                    raise CustomModelCredentialError(PROVIDER_UNKNOWN)
                log_dropped_credential_fields(self.api_key, provider_str, "call_llm")
                payload["custom_llm_provider"] = provider_str
                # Reuse exactly the configuration checked before dispatch;
                # never reread the raw aliases after the credential check.
                # A stored Bedrock or SageMaker key pair, or an Azure
                # configuration, is sent with the call, so the call runs on the
                # model's own credentials and never on the deployment's.
                if provider_str in ("bedrock", "sagemaker") or provider_str.startswith(
                    "azure"
                ):
                    payload.update(stored)
                elif provider_str.startswith("vertex_ai"):
                    vertex_location = stored.get("location")
                    creds = {k: v for k, v in stored.items() if k != "location"}
                    payload["vertex_credentials"] = json.dumps(creds)
                    if vertex_location:
                        payload["vertex_location"] = vertex_location
                elif provider_str == "openai":
                    if "key" in stored:
                        api_key_dict = dict(stored)
                        if "api_base" in api_key_dict:
                            api_key_dict["api_key"] = api_key_dict.pop("key")
                            payload.update(api_key_dict)
                        else:
                            key_value = api_key_dict.get("key")
                            if isinstance(key_value, str):
                                payload["api_key"] = key_value

                # A tenant base URL is called through a guarded client
                # (checked, pinned connection; no redirects; metadata headers
                # dropped).
                endpoint_call = calls_endpoint_url(payload)
                key_arguments = {}
            else:
                key_arguments = {"api_key": self.api_key}
            # A Vertex model given no service-account key of the customer's
            # own (no key, a key alone, an empty configuration or a location
            # alone) is refused before the call. A model on the
            # organization's Future AGI credits went to the managed route
            # above; the platform's own features call their own helper
            # (platform_model.call_platform_model).
            refuse_vertex_call_without_a_service_account_key(
                provider, {**payload, **key_arguments}
            )
            if isinstance(self.api_key, dict):
                response = guarded_completion(
                    **payload,
                    **{
                        "num_retries": LITELLM_NUM_RETRIES,
                        "retry_strategy": LITELLM_RETRY_STRATEGY,
                        **self._deadline_call_arguments(),
                    },
                    drop_params=True,
                )
            else:
                mark_paid_dispatch()
                response = litellm.completion(
                    **payload,
                    api_key=self.api_key,
                    **{
                        "num_retries": LITELLM_NUM_RETRIES,
                        "retry_strategy": LITELLM_RETRY_STRATEGY,
                        **self._deadline_call_arguments(),
                    },
                    drop_params=True,
                )

            self._validate_judge_choice(response)
            self._update_token_usage(response)
            self._update_cost(response)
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
        except EmptyCompletionError:
            raise
        except Exception as e:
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
            if endpoint_call:
                # The provider's text can carry the endpoint's body (a
                # redirect target's answer included) or its URL.
                root_msg = endpoint_call_error_message(e)
            logger.error(
                "llm_call_failed",
                model=self.model_name,
                provider=provider,
                error=root_msg,
                error_type=type(current).__name__,
                exc_info=not endpoint_call,
            )
            # An endpoint call drops the chain too: callers log the error
            # with its traceback, which would carry the provider's text.
            raise ValueError(f"LLM call failed ({self.model_name}): {root_msg}") from (
                None if endpoint_call else e
            )
