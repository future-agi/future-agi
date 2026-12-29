"""Resolve an executable LLM provider for synthetic data generation.

On hosted deployments with Google Vertex AI credentials configured, synthetic
data keeps its default Vertex Gemini model. On self-hosted / standalone
deployments (which lack platform Google credentials), this resolver falls back
cleanly to:
1. The organization's / workspace's configured BYOK provider API keys
   (OpenRouter, OpenAI, Anthropic — in deterministic priority order),
2. Self-hosted deployment environment variables (OPENROUTER_API_KEY,
   OPENAI_API_KEY, ANTHROPIC_API_KEY),
and raises ``SyntheticDataCredentialsError`` with a clear, actionable message
when no provider credentials are configured anywhere.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import structlog

logger = structlog.get_logger(__name__)

# Deterministic fallback order for self-hosted / org-BYOK synthetic generation.
FALLBACK_PROVIDER_SPECS: tuple[tuple[str, str, str, int], ...] = (
    # (provider, default_model_name, env_var, max_tokens_cap)
    ("openrouter", "openrouter/openai/gpt-4o-mini", "OPENROUTER_API_KEY", 16000),
    ("openai", "gpt-4o-mini", "OPENAI_API_KEY", 16000),
    ("anthropic", "anthropic/claude-sonnet-4-20250514", "ANTHROPIC_API_KEY", 16000),
)

_PROVIDER_SPEC_BY_NAME: dict[str, tuple[str, str, int]] = {
    provider: (model_name, env_var, max_cap)
    for provider, model_name, env_var, max_cap in FALLBACK_PROVIDER_SPECS
}

MISSING_SYNTHETIC_CREDENTIALS_MESSAGE = (
    "No LLM provider credentials are configured for synthetic data generation. "
    "Configure an OpenRouter, OpenAI, or Anthropic API key in Provider API Keys "
    "(or set OPENROUTER_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY, or Google "
    "Vertex AI credentials) and retry."
)


class SyntheticDataCredentialsError(ValueError):
    """Actionable error raised when no LLM provider is configured for synthetic generation."""


@dataclass(frozen=True)
class ResolvedSyntheticLLM:
    provider: str
    model_name: str
    api_key: str | None
    temperature: float
    max_tokens: int
    source: str


def vertex_credentials_configured() -> bool:
    """Return True when platform Vertex AI credentials are present in the environment."""
    return bool(
        (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
        and (os.getenv("GOOGLE_CLOUD_PROJECT") or "").strip()
    )


def _lookup_org_byok_key(
    provider: str,
    organization_id: str | None,
    workspace_id: str | None = None,
) -> str | None:
    """Return the decrypted BYOK key for ``provider``, or None if there is none.

    Provider API keys use the same lookup as prompt and eval execution
    (``LiteLLMModelManager._find_api_key_entry``): the workspace's own key, else
    the organization-level key (saved with no workspace), and never a key saved
    in another workspace. Without a workspace id it uses the organization's
    default workspace, as execution does. The lookup filters explicitly rather
    than through the request's workspace context, so the request-time preflight
    and the Celery task resolve the same key. AI Gateway credentials, scoped the
    same way, are the fallback.
    """
    if not organization_id:
        return None
    try:
        from django.core.exceptions import ImproperlyConfigured
        from django.db import DatabaseError

        from agentic_eval.core_evals.run_prompt.litellm_models import (
            LiteLLMModelManager,
        )
        from model_hub.utils.model_endpoints import refuse_platform_values
    except ImportError:
        return None

    try:
        manager = LiteLLMModelManager("")
        if not workspace_id:
            workspace_id = manager._resolve_default_workspace_id(organization_id)
        entry = manager._find_api_key_entry(organization_id, workspace_id, provider)
        if entry is not None:
            try:
                key_val = entry.actual_key
            except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
                logger.debug(
                    "synthetic_byok_key_read_failed",
                    provider=provider,
                    error_type=type(exc).__name__,
                )
                key_val = None
            if isinstance(key_val, str) and key_val.strip():
                try:
                    refuse_platform_values(key_val)
                    return key_val.strip()
                except ValueError as exc:
                    logger.debug(
                        "synthetic_byok_key_rejected",
                        provider=provider,
                        error_type=type(exc).__name__,
                    )

        from model_hub.services.gateway_provider_keys import (
            lookup_gateway_provider_credential,
        )

        gw_plain_key, _gw_cfg = lookup_gateway_provider_credential(
            organization_id, provider, workspace_id=workspace_id
        )
        if isinstance(gw_plain_key, str) and gw_plain_key.strip():
            try:
                refuse_platform_values(gw_plain_key)
                return gw_plain_key.strip()
            except ValueError as exc:
                logger.debug(
                    "synthetic_gateway_byok_key_rejected",
                    provider=provider,
                    error_type=type(exc).__name__,
                )
    except (
        DatabaseError,
        ImproperlyConfigured,
        LookupError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
    ) as exc:
        logger.warning(
            "synthetic_byok_key_lookup_failed",
            provider=provider,
            error_type=type(exc).__name__,
        )
    return None


def _lookup_env_key(env_var: str) -> str | None:
    val = (os.getenv(env_var) or "").strip()
    return val or None


def resolve_synthetic_llm_config(
    *,
    model_name: str,
    provider: str,
    temperature: float = 0.2,
    max_tokens: int = 50000,
    api_key: str | None = None,
    organization_id: str | None = None,
    workspace_id: str | None = None,
) -> ResolvedSyntheticLLM:
    """Resolve the model, provider, and API key for SyntheticDataAgent.

    1. Explicit non-Vertex provider + explicit ``api_key`` -> honor directly.
    2. Requested ``vertex_ai`` -> use it if Google credentials are configured;
       otherwise fall back to org/workspace BYOK keys (OpenRouter -> OpenAI ->
       Anthropic) and then deployment environment keys.
    3. Explicit non-Vertex provider without ``api_key`` -> check org/workspace
       BYOK key, then provider env var, then fallback providers.
    4. If nothing is configured -> raise ``SyntheticDataCredentialsError``.
    """
    explicit_key = (
        api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
    )
    requested_provider = (provider or "").strip().lower()

    if requested_provider and requested_provider != "vertex_ai":
        if explicit_key:
            return ResolvedSyntheticLLM(
                provider=requested_provider,
                model_name=model_name,
                api_key=explicit_key,
                temperature=temperature,
                max_tokens=max_tokens,
                source="explicit_api_key",
            )
        spec = _PROVIDER_SPEC_BY_NAME.get(requested_provider)
        if spec is not None:
            _default_model, env_var, max_cap = spec
            byok = _lookup_org_byok_key(
                requested_provider, organization_id, workspace_id
            )
            if byok:
                return ResolvedSyntheticLLM(
                    provider=requested_provider,
                    model_name=model_name,
                    api_key=byok,
                    temperature=temperature,
                    max_tokens=min(max_tokens, max_cap),
                    source="org_byok",
                )
            env_key = _lookup_env_key(env_var)
            if env_key:
                return ResolvedSyntheticLLM(
                    provider=requested_provider,
                    model_name=model_name,
                    api_key=env_key,
                    temperature=temperature,
                    max_tokens=min(max_tokens, max_cap),
                    source="env",
                )
        else:
            # Other explicitly requested providers (e.g. vllm, bedrock) pass through.
            return ResolvedSyntheticLLM(
                provider=requested_provider,
                model_name=model_name,
                api_key=None,
                temperature=temperature,
                max_tokens=max_tokens,
                source="explicit_provider",
            )

    if requested_provider == "vertex_ai" and vertex_credentials_configured():
        return ResolvedSyntheticLLM(
            provider="vertex_ai",
            model_name=model_name,
            api_key=explicit_key,
            temperature=temperature,
            max_tokens=max_tokens,
            source="vertex_env",
        )

    # Fallback pass 1: Organization / workspace BYOK keys (OpenRouter -> OpenAI -> Anthropic)
    if organization_id:
        for fb_provider, fb_model, _env_var, max_cap in FALLBACK_PROVIDER_SPECS:
            byok_key = _lookup_org_byok_key(fb_provider, organization_id, workspace_id)
            if byok_key:
                logger.info(
                    "synthetic_data_using_org_byok_fallback",
                    provider=fb_provider,
                    model_name=fb_model,
                )
                return ResolvedSyntheticLLM(
                    provider=fb_provider,
                    model_name=fb_model,
                    api_key=byok_key,
                    temperature=temperature,
                    max_tokens=min(max_tokens, max_cap),
                    source="org_byok_fallback",
                )

    # Fallback pass 2: Self-hosted deployment environment variables
    for fb_provider, fb_model, env_var, max_cap in FALLBACK_PROVIDER_SPECS:
        env_key = _lookup_env_key(env_var)
        if env_key:
            logger.info(
                "synthetic_data_using_env_fallback",
                provider=fb_provider,
                model_name=fb_model,
                env_var=env_var,
            )
            return ResolvedSyntheticLLM(
                provider=fb_provider,
                model_name=fb_model,
                api_key=env_key,
                temperature=temperature,
                max_tokens=min(max_tokens, max_cap),
                source="env_fallback",
            )

    raise SyntheticDataCredentialsError(MISSING_SYNTHETIC_CREDENTIALS_MESSAGE)
