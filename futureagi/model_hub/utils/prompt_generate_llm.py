"""Resolve an executable LLM model, provider, and API key for prompt generation.

On hosted deployments where ``BEDROCK_SONNET_ARN`` is configured, prompt
generation keeps its default Bedrock Claude model. On standalone / self-hosted
deployments (where ``BEDROCK_SONNET_ARN`` is unset or empty), this resolver
never dispatches an empty model ID; instead it resolves:

1. Optional ``PROMPT_GENERATE_MODEL`` (and optional ``PROMPT_GENERATE_PROVIDER``)
   environment override.
2. Configured ``BEDROCK_SONNET_ARN`` (hosted default).
3. The organization's / workspace's active BYOK provider key — checking both
   Model Hub ``ApiKey`` rows and AI Gateway ``AgentccProviderCredential`` rows
   in deterministic priority order (``openrouter`` -> ``openai`` -> ``anthropic``).
4. Self-hosted deployment environment variables (``OPENROUTER_API_KEY``,
   ``OPENAI_API_KEY``, ``ANTHROPIC_API_KEY``).

If no usable model/provider key exists anywhere, raises
``PromptGenerateCredentialsError`` with an actionable message instead of
calling the gateway or LiteLLM with an empty model ID.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import structlog
from cryptography.fernet import InvalidToken
from django.db import DatabaseError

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

# Deterministic fallback order for standalone / org-BYOK prompt generation.
FALLBACK_PROVIDER_SPECS: tuple[tuple[str, str, str, int], ...] = (
    # (provider, default_model_name, env_var, max_tokens_cap)
    ("openrouter", "openrouter/openai/gpt-4o-mini", "OPENROUTER_API_KEY", 8100),
    ("openai", "gpt-4o-mini", "OPENAI_API_KEY", 8100),
    ("anthropic", "anthropic/claude-sonnet-4-6", "ANTHROPIC_API_KEY", 8100),
)

MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE = (
    "No LLM provider credentials are configured for prompt generation. "
    "Connect an OpenRouter, OpenAI, or Anthropic API key in AI Gateway > "
    "Providers (or set BEDROCK_SONNET_ARN, OPENROUTER_API_KEY, OPENAI_API_KEY, "
    "or ANTHROPIC_API_KEY) and retry."
)

_PLATFORM_SENTINEL_KEYS = frozenset({"platform", "managed", "default", "none", "null"})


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
    if lowered.startswith("anthropic/") or "claude" in lowered:
        return "anthropic"
    if lowered.startswith("vertex_ai/"):
        return "vertex_ai"
    if lowered.startswith("groq/"):
        return "groq"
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

    A Model Hub key its provider rejected on the latest call is skipped, so it
    does not go before a key that works. Saving a new key clears that mark.
    """
    if not organization_id:
        return None

    # 1. Model Hub ApiKey rows (workspace-scoped first, then org-scoped)
    try:
        from model_hub.models.api_key import ApiKey

        base_qs = ApiKey.objects.filter(
            organization_id=organization_id,
            provider=provider,
            deleted=False,
            auth_failed_at__isnull=True,
        )
        candidates = []
        if workspace_id:
            candidates.extend(
                list(
                    base_qs.filter(workspace_id=workspace_id).order_by("-updated_at")[
                        :2
                    ]
                )
            )
        candidates.extend(
            list(base_qs.filter(workspace__isnull=True).order_by("-updated_at")[:2])
        )
        if not candidates:
            candidates.extend(list(base_qs.order_by("-updated_at")[:2]))

        for row in candidates:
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

    # 2. AI Gateway BYOK provider credentials
    try:
        from agentcc.models.provider_credential import AgentccProviderCredential
        from integrations.services.credentials import CredentialManager
        from model_hub.services.gateway_provider_keys import is_custom_base_url

        gw_qs = AgentccProviderCredential.no_workspace_objects.filter(
            organization_id=organization_id,
            provider_name__iexact=provider,
            is_active=True,
            deleted=False,
        )
        gw_candidates = []
        if workspace_id:
            gw_candidates.extend(
                list(
                    gw_qs.filter(workspace_id=workspace_id).order_by("-updated_at")[:2]
                )
            )
        gw_candidates.extend(
            list(gw_qs.filter(workspace__isnull=True).order_by("-updated_at")[:2])
        )
        if not gw_candidates:
            gw_candidates.extend(list(gw_qs.order_by("-updated_at")[:2]))

        for gw_row in gw_candidates:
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


def resolve_prompt_generate_llm_config(
    *,
    default_model_name: str = "",
    default_provider: str = "aws_bedrock_anthropic",
    temperature: float = 0.2,
    max_tokens: int = 8100,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> ResolvedPromptGenerateLLM:
    """Resolve a non-empty model, provider, and API key for prompt generation.

    Never returns an empty ``model_name``. Raises
    ``PromptGenerateCredentialsError`` when no model/provider credentials exist.
    """
    # 1. Explicit env override for self-hosted deployments
    override_model = (os.getenv("PROMPT_GENERATE_MODEL") or "").strip()
    if override_model:
        override_provider = (
            os.getenv("PROMPT_GENERATE_PROVIDER") or ""
        ).strip().lower() or _infer_provider(override_model)
        byok_key = _lookup_org_byok_key(
            override_provider,
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
        env_var_map = {p: env_var for p, _, env_var, _ in FALLBACK_PROVIDER_SPECS}
        env_key = (
            _lookup_env_key(env_var_map[override_provider])
            if override_provider in env_var_map
            else None
        )
        return ResolvedPromptGenerateLLM(
            provider=override_provider,
            model_name=override_model,
            api_key=byok_key or env_key,
            temperature=temperature,
            max_tokens=max_tokens,
            source="env_override",
        )

    # 2. Hosted Bedrock ARN (check runtime env too in case env changed after import)
    bedrock_arn = (default_model_name or "").strip() or (
        os.getenv("BEDROCK_SONNET_ARN") or ""
    ).strip()
    if bedrock_arn:
        return ResolvedPromptGenerateLLM(
            provider=default_provider or "aws_bedrock_anthropic",
            model_name=bedrock_arn,
            api_key=None,
            temperature=temperature,
            max_tokens=max_tokens,
            source="bedrock_default",
        )

    # 3. Organization / workspace BYOK keys (Model Hub + AI Gateway)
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

    # 4. Deployment environment provider keys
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
    and improvement never call the gateway or LiteLLM with an empty model ID.
    """
    from agentic_eval.core.llm.llm import LLM

    base_config = getattr(generator, "_config", None)
    resolved = resolve_prompt_generate_llm_config(
        default_model_name=getattr(base_config, "model_name", "") or "",
        default_provider=getattr(base_config, "provider", "")
        or "aws_bedrock_anthropic",
        temperature=getattr(base_config, "temperature", 0.2),
        max_tokens=getattr(base_config, "max_tokens", 8100),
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
        org_id=str(organization_id) if organization_id else None,
    )
    if organization_id is not None and hasattr(generator, "organization_id"):
        generator.organization_id = str(organization_id)
    return resolved
