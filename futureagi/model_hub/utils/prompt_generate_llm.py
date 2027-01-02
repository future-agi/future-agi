"""Resolve an executable LLM for prompt generation.

On FutureAGI Cloud, Generate Prompt, Improve Prompt, and Prompt Suggestions are
platform features billed in AI credits. They run on the platform's own models
through the internal AI Gateway, never on a customer's own provider keys:

1. Optional ``PROMPT_GENERATE_MODEL`` (and optional ``PROMPT_GENERATE_PROVIDER``)
   operator environment override (e.g., ``vertex_ai/gemini-4-neon``).
2. Internal platform default (``vertex_ai/gemini-3.8-flash``).

On self-hosted deployments the first configured credential is used.
``AGENTCC_INTERNAL_API_KEY`` is not one of them: every installer sets it for the
local gateway, which has no platform Vertex provider.

1. ``PROMPT_GENERATE_MODEL`` override, with the key of its provider.
2. Direct Vertex AI credentials, when the credentials file is complete.
3. ``BEDROCK_SONNET_ARN``.
4. The workspace's own provider key, else the organization-wide one, from Model
   Hub or the AI Gateway (``openrouter`` -> ``openai`` -> ``anthropic``).
5. ``OPENROUTER_API_KEY``, ``OPENAI_API_KEY``, or ``ANTHROPIC_API_KEY``.

If no usable credentials exist, raises ``PromptGenerateCredentialsError`` with
an actionable message instead of calling a provider with an empty model ID.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import structlog
from cryptography.fernet import InvalidToken
from django.db import DatabaseError

from agentic_eval.core.utils.model_config import ModelConfigs

logger = structlog.get_logger(__name__)

_CREDENTIAL_LOOKUP_ERRORS = (
    DatabaseError,
    ImportError,
    InvalidToken,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RuntimeError,
)

DEFAULT_PLATFORM_PROVIDER = ModelConfigs.VERTEX_GEMINI_3_8_FLASH.provider
DEFAULT_PLATFORM_MODEL = ModelConfigs.VERTEX_GEMINI_3_8_FLASH.model_name

# Deterministic fallback order for self-hosted deployments without Vertex or
# Bedrock: saved organization keys first, then deployment env keys.
FALLBACK_PROVIDER_SPECS: tuple[tuple[str, str, str, int], ...] = (
    # (provider, default_model_name, env_var, max_tokens_cap)
    ("openrouter", "openrouter/openai/gpt-4o-mini", "OPENROUTER_API_KEY", 8100),
    ("openai", "gpt-4o-mini", "OPENAI_API_KEY", 8100),
    ("anthropic", "anthropic/claude-sonnet-4-6", "ANTHROPIC_API_KEY", 8100),
)

# Env keys a self-hosted PROMPT_GENERATE_MODEL override can use, by provider.
_OVERRIDE_ENV_VARS: dict[str, tuple[str, ...]] = {
    **{provider: (env_var,) for provider, _, env_var, _ in FALLBACK_PROVIDER_SPECS},
    "groq": ("GORQ_API_KEY", "GROQ_API_KEY"),
    "xai": ("XAI_API_KEY",),
}

# Messages of PromptGenerateCredentialsError are shown in the UI, which replaces a
# text over 240 characters or with a line break by "Something went wrong"
# (frontend/src/utils/safeMessage.js). Keep each one short, on one line, and free
# of configured values such as the model name, whose length is not limited.
MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE = (
    "No prompt credentials. Add an OpenRouter, OpenAI, or Anthropic key in "
    "Provider API Keys or AI Gateway > Providers, or ask your administrator to "
    "configure Vertex AI, Bedrock, or a deployment key."
)

_PLATFORM_SENTINEL_KEYS = frozenset({"platform", "managed", "default", "none", "null"})

# What google-auth needs in a credentials file, by its "type".
_GOOGLE_CREDENTIAL_FIELDS: dict[str, tuple[str, ...]] = {
    "service_account": ("client_email", "private_key", "token_uri"),
    "authorized_user": ("client_id", "client_secret", "refresh_token"),
    "external_account": (
        "audience",
        "subject_token_type",
        "token_url",
        "credential_source",
    ),
    "external_account_authorized_user": (
        "client_id",
        "client_secret",
        "refresh_token",
        "token_url",
    ),
    "impersonated_service_account": (
        "service_account_impersonation_url",
        "source_credentials",
    ),
}
# The types google-auth accepts as "source_credentials" of an impersonation.
_GOOGLE_SOURCE_TYPES = frozenset(
    {"service_account", "authorized_user", "external_account_authorized_user"}
)
# The "subject_token_type" that makes google-auth read an external account as AWS.
_AWS_SUBJECT_TOKEN_TYPE = "urn:ietf:params:aws:token-type:aws4_request"
# An access token without refresh fields must stay valid for longer than this.
# google-auth 2.47.0 treats a token as stale 3 min 45 s before its expiry.
_MIN_TOKEN_LIFETIME = timedelta(minutes=5)
# The "expiry" of an access token: UTC, with or without a fraction and the "Z".
_UTC_EXPIRY = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?Z?")


class PromptGenerateCredentialsError(ValueError):
    """Raised when no model or provider is configured for prompt generation."""


@dataclass(frozen=True)
class ResolvedPromptGenerateLLM:
    provider: str
    model_name: str
    api_key: str | None
    temperature: float
    max_tokens: int
    source: str


def _infer_provider(model_name: str) -> str:
    lowered = model_name.strip().lower()
    if lowered.startswith("openrouter/"):
        return "openrouter"
    if lowered.startswith("bedrock/") or lowered.startswith("arn:aws:bedrock:"):
        return "aws_bedrock_anthropic"
    # Before the Claude check: Vertex AI serves Claude models too.
    if lowered.startswith("vertex_ai/"):
        return "vertex_ai"
    if lowered.startswith("anthropic/") or "claude" in lowered:
        return "anthropic"
    if lowered.startswith("gemini-"):
        return "vertex_ai"
    if lowered.startswith("groq/"):
        return "groq"
    if lowered.startswith("xai/") or lowered.startswith("grok-"):
        return "xai"
    return "openai"


def _clean_credential_value(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    if not cleaned or cleaned.lower() in _PLATFORM_SENTINEL_KEYS:
        return None
    return cleaned


def _lookup_org_byok_key(
    provider: str,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> str | None:
    """Fetch a decrypted org/workspace BYOK key for ``provider``.

    Uses the key saved in ``workspace_id``, else the organization-wide one (saved
    without a workspace), and never a key saved in another workspace. A workspace
    key in either store goes before an organization-wide key in the other; within
    one scope, Model Hub goes before the AI Gateway.
    """
    if not organization_id:
        return None
    scopes: list[dict[str, Any]] = [{"workspace__isnull": True}]
    if workspace_id:
        scopes.insert(0, {"workspace_id": workspace_id})
    for scope in scopes:
        for lookup in (_lookup_model_hub_key, _lookup_gateway_key):
            key = lookup(provider, organization_id, scope)
            if key:
                return key
    return None


def _lookup_model_hub_key(
    provider: str, organization_id: Any, scope: dict[str, Any]
) -> str | None:
    """The newest usable Model Hub key of ``provider`` in one workspace ``scope``.

    The scope is filtered here and not by the request's workspace context, so a
    request and a background job find the same key.

    A key its provider rejected on the latest call is skipped, so it does not go
    before a key that works. Saving a new key clears that mark.
    """
    try:
        from model_hub.models.api_key import ApiKey

        rows = ApiKey.no_workspace_objects.filter(
            organization_id=organization_id,
            provider=provider,
            deleted=False,
            auth_failed_at__isnull=True,
            **scope,
        ).order_by("-updated_at")
        for row in rows:
            try:
                key_val = _clean_credential_value(row.actual_key)
            except _CREDENTIAL_LOOKUP_ERRORS as exc:
                logger.warning(
                    "prompt_generate_model_hub_key_decrypt_failed",
                    provider=provider,
                    error_type=type(exc).__name__,
                )
                continue
            if key_val:
                return key_val
    except _CREDENTIAL_LOOKUP_ERRORS as exc:
        logger.warning(
            "prompt_generate_model_hub_key_lookup_failed",
            provider=provider,
            error_type=type(exc).__name__,
        )
    return None


def _lookup_gateway_key(
    provider: str, organization_id: Any, scope: dict[str, Any]
) -> str | None:
    """The newest usable AI Gateway key of ``provider`` in one workspace ``scope``."""
    try:
        from agentcc.models.provider_credential import AgentccProviderCredential
        from integrations.services.credentials import CredentialManager
        from model_hub.services.gateway_provider_keys import is_custom_base_url

        gw_rows = AgentccProviderCredential.no_workspace_objects.filter(
            organization_id=organization_id,
            provider_name__iexact=provider,
            is_active=True,
            deleted=False,
            **scope,
        ).order_by("-updated_at")
        for gw_row in gw_rows:
            if is_custom_base_url(provider, gw_row):
                # Prompt generation calls the provider's own address, so a key
                # saved for another base URL is not one it can use.
                continue
            try:
                raw_blob = gw_row.encrypted_credentials
                if isinstance(raw_blob, memoryview):
                    raw_blob = raw_blob.tobytes()
                decrypted: Any = CredentialManager.decrypt(raw_blob)
                if isinstance(decrypted, dict):
                    plain_key = (
                        decrypted.get("api_key")
                        or decrypted.get("apiKey")
                        or decrypted.get("token")
                    )
                else:
                    plain_key = decrypted
                key_val = _clean_credential_value(plain_key)
            except _CREDENTIAL_LOOKUP_ERRORS as exc:
                logger.warning(
                    "prompt_generate_gateway_key_decrypt_failed",
                    provider=provider,
                    error_type=type(exc).__name__,
                )
                continue
            if key_val:
                return key_val
    except _CREDENTIAL_LOOKUP_ERRORS as exc:
        logger.warning(
            "prompt_generate_gateway_key_lookup_failed",
            provider=provider,
            error_type=type(exc).__name__,
        )
    return None


def _lookup_env_key(env_var: str) -> str | None:
    val = (os.getenv(env_var) or "").strip()
    return val or None


def _is_cloud_deployment() -> bool:
    """Return True when running on FutureAGI Cloud."""
    try:
        from ee.usage.deployment import DeploymentMode

        return bool(DeploymentMode.is_cloud())
    except (ImportError, AttributeError, RuntimeError):
        return False


def _has_platform_gateway() -> bool:
    """Return True on Cloud when the internal platform gateway is configured.

    Self-hosted installers set ``AGENTCC_INTERNAL_API_KEY`` for their own local
    gateway, so off Cloud the key does not mean platform models are available.
    """
    if not _is_cloud_deployment():
        return False
    try:
        from ee.usage.services.gateway_llm_client import _resolve_gateway_config

        base_url, api_key, mode = _resolve_gateway_config()
        return bool(base_url and api_key and mode == "cloud")
    except (ImportError, AttributeError, RuntimeError):
        return bool((os.getenv("AGENTCC_INTERNAL_API_KEY") or "").strip())


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _utcnow() -> datetime:
    """The current time in UTC without a timezone, as google-auth compares it."""
    return datetime.now(UTC).replace(tzinfo=None)


def _names_external_source(source: Any, subject_token_type: Any) -> bool:
    """Whether a ``credential_source`` says where google-auth gets the token.

    Selects the kind of source in google-auth's order: AWS by the token type, an
    executable, else one file, URL, or certificate. Each kind must have the fields
    it needs. The source itself is not read or called.
    """
    if not isinstance(source, dict):
        return False
    if subject_token_type == _AWS_SUBJECT_TOKEN_TYPE:
        return _is_aws_source(source)
    executable = source.get("executable")
    if executable is not None:
        return isinstance(executable, dict) and _is_text(executable.get("command"))
    return _is_identity_pool_source(source)


def _is_aws_source(source: dict[str, Any]) -> bool:
    """Whether ``source`` is AWS version 1, the only one google-auth supports.

    Its "url" is the metadata server, which does not replace the other fields.
    """
    environment_id = source.get("environment_id")
    if not isinstance(environment_id, str):
        return False
    if re.fullmatch(r"aws0*1", environment_id) is None:
        return False
    return _is_text(source.get("regional_cred_verification_url"))


def _is_identity_pool_source(source: dict[str, Any]) -> bool:
    """Whether ``source`` is exactly one usable file, URL, or certificate."""
    if "environment_id" in source:  # google-auth allows it for AWS only
        return False
    kinds = [k for k in ("file", "url", "certificate") if source.get(k) is not None]
    if len(kinds) != 1:
        return False
    value = source[kinds[0]]
    if kinds[0] == "certificate":
        return _is_certificate_source(value)
    return _is_text(value) and _is_token_format(source.get("format", {}))


def _is_certificate_source(certificate: Any) -> bool:
    """Whether ``certificate`` names its configuration file or the default one."""
    if not isinstance(certificate, dict):
        return False
    location = certificate.get("certificate_config_location")
    use_default = certificate.get("use_default_certificate_config")
    if location:
        return _is_text(location) and not use_default
    return use_default is True


def _is_token_format(token_format: Any) -> bool:
    """Whether google-auth can read a token in ``token_format``: text or JSON."""
    if not isinstance(token_format, dict):
        return False
    format_type = token_format.get("type") or "text"
    if format_type == "json":
        return _is_text(token_format.get("subject_token_field_name"))
    return bool(format_type == "text")


def _has_fresh_user_token(info: Any) -> bool:
    """Whether ``info`` is an external account user with a fresh access token.

    google-auth can impersonate with that token and no refresh fields. This is not
    enough for a user credential on its own, which is refreshed when it is loaded.
    """
    if not isinstance(info, dict):
        return False
    if info.get("type") != "external_account_authorized_user":
        return False
    expiry = info.get("expiry")
    if not _is_text(info.get("token")) or not isinstance(expiry, str):
        return False
    match = _UTC_EXPIRY.fullmatch(expiry)
    if match is None:
        return False
    try:
        expires_at = datetime.strptime(match[1], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return expires_at > _utcnow() + _MIN_TOKEN_LIFETIME


def _is_complete_google_credential(
    info: Any, types: Collection[str] = _GOOGLE_CREDENTIAL_FIELDS.keys()
) -> bool:
    """Whether ``info`` is one of ``types`` with every field google-auth needs.

    Checks the structure only: nothing is sent, and a key or token that Google
    would refuse is not detected.
    """
    if not isinstance(info, dict):
        return False
    credential_type = info.get("type")
    if not isinstance(credential_type, str) or credential_type not in types:
        return False
    for field in _GOOGLE_CREDENTIAL_FIELDS[credential_type]:
        value = info.get(field)
        if field == "credential_source":
            if not _names_external_source(value, info.get("subject_token_type")):
                return False
        elif field == "source_credentials":
            if not (
                _is_complete_google_credential(value, _GOOGLE_SOURCE_TYPES)
                or _has_fresh_user_token(value)
            ):
                return False
        elif not _is_text(value):
            return False
    return True


def _has_vertex_credentials() -> bool:
    """Return True when a project and a complete Google credentials file are set."""
    creds_path = (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    project = (os.getenv("GOOGLE_CLOUD_PROJECT") or "").strip()
    if not creds_path or not project:
        return False
    try:
        parsed = json.loads(Path(creds_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return _is_complete_google_credential(parsed)


def _self_hosted_override_key(
    provider: str,
    *,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> str | None:
    """Key for a self-hosted ``PROMPT_GENERATE_MODEL`` override.

    Vertex AI and Bedrock use deployment credentials, so they return ``None``.
    Raises ``PromptGenerateCredentialsError`` when the credentials are missing,
    or when xAI has a saved key and a different ``XAI_API_KEY``.
    """
    if provider == DEFAULT_PLATFORM_PROVIDER:
        if not _has_vertex_credentials():
            raise PromptGenerateCredentialsError(
                "PROMPT_GENERATE_MODEL requires Vertex AI credentials. Set "
                "GOOGLE_APPLICATION_CREDENTIALS to a complete Google credentials "
                "JSON file, and set GOOGLE_CLOUD_PROJECT."
            )
        return None
    if provider == "aws_bedrock_anthropic":
        return None

    key = _lookup_org_byok_key(
        provider, organization_id=organization_id, workspace_id=workspace_id
    )
    if key:
        if provider == "xai" and _lookup_env_key("XAI_API_KEY") not in (None, key):
            # LLM builds no client when the two keys differ, and xAI calls need
            # that client. Other providers are called with the saved key itself.
            raise PromptGenerateCredentialsError(
                "PROMPT_GENERATE_MODEL has two different xAI API keys: the saved "
                "xAI key (Provider API Keys or AI Gateway > Providers) and the "
                "XAI_API_KEY environment variable. Remove one or make them equal."
            )
        return key
    env_vars = _OVERRIDE_ENV_VARS.get(provider, ())
    for env_var in env_vars:
        key = _lookup_env_key(env_var)
        if key:
            return key
    if env_vars:
        raise PromptGenerateCredentialsError(
            f"PROMPT_GENERATE_MODEL requires an API key for {provider}. Add it in "
            "Provider API Keys or AI Gateway > Providers, or set "
            f"{' or '.join(env_vars)}."
        )
    return None


def resolve_prompt_generate_llm_config(
    *,
    default_model_name: str = "",
    default_provider: str = DEFAULT_PLATFORM_PROVIDER,
    temperature: float = 0.2,
    max_tokens: int = ModelConfigs.VERTEX_GEMINI_3_8_FLASH.max_tokens,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> ResolvedPromptGenerateLLM:
    """Resolve a non-empty model, provider, and key for prompt generation.

    Never returns an empty ``model_name``. ``organization_id`` and
    ``workspace_id`` select saved provider keys on self-hosted deployments only;
    Cloud never reads them. Raises ``PromptGenerateCredentialsError`` when no
    usable credentials exist.
    """
    is_cloud = _is_cloud_deployment()
    if is_cloud and not _has_platform_gateway():
        raise PromptGenerateCredentialsError(
            "Internal AI Gateway credentials (AGENTCC_INTERNAL_API_KEY) are "
            "required for prompt generation on Cloud deployments."
        )

    # 1. Explicit operator env override (e.g., PROMPT_GENERATE_MODEL=vertex_ai/gemini-4-neon)
    override_model = (os.getenv("PROMPT_GENERATE_MODEL") or "").strip()
    if override_model:
        override_provider = (
            os.getenv("PROMPT_GENERATE_PROVIDER") or ""
        ).strip().lower() or _infer_provider(override_model)
        override_key: str | None = None
        if not is_cloud:
            override_key = _self_hosted_override_key(
                override_provider,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
        return ResolvedPromptGenerateLLM(
            provider=override_provider,
            model_name=override_model,
            api_key=override_key,
            temperature=temperature,
            max_tokens=max_tokens,
            source="env_override",
        )

    # 2. Gemini Flash default, through the internal gateway on Cloud or with
    # direct Vertex credentials on self-hosted. Cloud always returns here.
    if is_cloud or _has_vertex_credentials():
        platform_model = (
            (default_model_name or "").strip()
            if default_provider == DEFAULT_PLATFORM_PROVIDER
            else ""
        ) or DEFAULT_PLATFORM_MODEL
        return ResolvedPromptGenerateLLM(
            provider=DEFAULT_PLATFORM_PROVIDER,
            model_name=platform_model,
            api_key=None,
            temperature=temperature,
            max_tokens=max_tokens,
            source="platform_default",
        )

    # 3. Self-hosted Bedrock ARN fallback when no Vertex creds exist
    bedrock_arn = (
        (default_model_name or "").strip()
        if default_provider == "aws_bedrock_anthropic"
        else ""
    ) or (os.getenv("BEDROCK_SONNET_ARN") or "").strip()
    if bedrock_arn:
        return ResolvedPromptGenerateLLM(
            provider="aws_bedrock_anthropic",
            model_name=bedrock_arn,
            api_key=None,
            temperature=temperature,
            max_tokens=max_tokens,
            source="bedrock_default",
        )

    # 4. Self-hosted organization / workspace provider keys (Model Hub + AI Gateway)
    for provider, model_name, _env_var, max_cap in FALLBACK_PROVIDER_SPECS:
        byok_key = _lookup_org_byok_key(
            provider, organization_id=organization_id, workspace_id=workspace_id
        )
        if byok_key:
            return ResolvedPromptGenerateLLM(
                provider=provider,
                model_name=model_name,
                api_key=byok_key,
                temperature=temperature,
                max_tokens=min(max_tokens, max_cap),
                source="org_byok_fallback",
            )

    # 5. Self-hosted deployment environment provider keys
    for provider, model_name, env_var, max_cap in FALLBACK_PROVIDER_SPECS:
        env_key = _lookup_env_key(env_var)
        if env_key:
            return ResolvedPromptGenerateLLM(
                provider=provider,
                model_name=model_name,
                api_key=env_key,
                temperature=temperature,
                max_tokens=min(max_tokens, max_cap),
                source="env_fallback",
            )

    raise PromptGenerateCredentialsError(MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE)


def configure_prompt_generator_llm(
    generator: Any,
    *,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> ResolvedPromptGenerateLLM:
    """Resolve and attach a non-empty LLM configuration to ``generator``.

    Replaces ``generator.llm`` and ``generator._config`` so prompt generation
    and improvement run on the resolved model: through the internal gateway on
    Cloud, directly at the provider on self-hosted. ``org_id=None`` keeps the
    internal gateway key clear of org-header mismatches and customer BYOK
    routing, while ``generator.organization_id`` stays populated for AI credit
    deduction.
    """
    from agentic_eval.core.llm.llm import LLM

    is_cloud = _is_cloud_deployment()
    base_config = getattr(generator, "_config", None)
    resolved = resolve_prompt_generate_llm_config(
        default_model_name=getattr(base_config, "model_name", "") or "",
        default_provider=getattr(base_config, "provider", "")
        or DEFAULT_PLATFORM_PROVIDER,
        temperature=getattr(base_config, "temperature", 0.2),
        max_tokens=getattr(
            base_config,
            "max_tokens",
            ModelConfigs.VERTEX_GEMINI_3_8_FLASH.max_tokens,
        ),
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
    generator._config = SimpleNamespace(
        provider=resolved.provider,
        model_name=resolved.model_name,
        temperature=resolved.temperature,
        max_tokens=resolved.max_tokens,
    )
    generator.llm = LLM(
        model_name=resolved.model_name,
        temperature=resolved.temperature,
        max_tokens=resolved.max_tokens,
        provider=resolved.provider,
        api_key=resolved.api_key,
        org_id=None,
        require_gateway=is_cloud,
    )
    generator.llm._disable_gateway_sdk_retries = True
    if not is_cloud:
        # LLM attaches the local gateway whenever AGENTCC_INTERNAL_API_KEY is
        # set. It has no platform provider, so call the resolved one directly.
        generator.llm._gateway_client = None
        generator.llm._async_gateway_client = None
    if organization_id is not None and hasattr(generator, "organization_id"):
        generator.organization_id = str(organization_id)
    return resolved
