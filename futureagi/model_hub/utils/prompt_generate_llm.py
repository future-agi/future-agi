"""Resolve an executable internal platform LLM for prompt generation.

Generate Prompt, Improve Prompt, and Prompt Suggestions are internal FutureAGI
platform features billed in AI credits. They run on the platform's own models
and credentials — never on a customer organization's or workspace's BYOK keys.

Resolution order:
1. Optional ``PROMPT_GENERATE_MODEL`` (and optional ``PROMPT_GENERATE_PROVIDER``)
   operator environment override (e.g., ``vertex_ai/gemini-4-neon``).
2. Internal platform default (``vertex_ai/gemini-3.8-flash``) whenever the
   internal platform gateway (``AGENTCC_INTERNAL_API_KEY``) or direct Vertex
   deployment credentials are configured.
3. Self-hosted deployment environment variables (``BEDROCK_SONNET_ARN``,
   ``OPENROUTER_API_KEY``, ``OPENAI_API_KEY``, ``ANTHROPIC_API_KEY``).

If no usable deployment credentials exist anywhere, raises
``PromptGenerateCredentialsError`` with an actionable message instead of
calling the gateway or LiteLLM with an empty model ID.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from agentic_eval.core.utils.model_config import ModelConfigs

DEFAULT_PLATFORM_PROVIDER = ModelConfigs.VERTEX_GEMINI_3_8_FLASH.provider
DEFAULT_PLATFORM_MODEL = ModelConfigs.VERTEX_GEMINI_3_8_FLASH.model_name

# Deterministic deployment-env fallback order for self-hosted deployments
# without the internal platform gateway or Vertex credentials.
FALLBACK_PROVIDER_SPECS: tuple[tuple[str, str, str, int], ...] = (
    # (provider, default_model_name, env_var, max_tokens_cap)
    ("openrouter", "openrouter/openai/gpt-4o-mini", "OPENROUTER_API_KEY", 8100),
    ("openai", "gpt-4o-mini", "OPENAI_API_KEY", 8100),
    ("anthropic", "anthropic/claude-sonnet-4-6", "ANTHROPIC_API_KEY", 8100),
)

MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE = (
    "No platform LLM credentials are configured for prompt generation. "
    "Configure the internal AI Gateway (AGENTCC_INTERNAL_API_KEY), Vertex AI "
    "credentials (GOOGLE_APPLICATION_CREDENTIALS and GOOGLE_CLOUD_PROJECT), "
    "or a deployment provider key (BEDROCK_SONNET_ARN, OPENROUTER_API_KEY, "
    "OPENAI_API_KEY, or ANTHROPIC_API_KEY) and retry."
)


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
    if lowered.startswith("anthropic/") or "claude" in lowered:
        return "anthropic"
    if lowered.startswith("vertex_ai/") or lowered.startswith("gemini-"):
        return "vertex_ai"
    if lowered.startswith("groq/"):
        return "groq"
    if lowered.startswith("xai/") or lowered.startswith("grok-"):
        return "xai"
    return "openai"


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
    """Return True when the internal platform gateway is active and configured."""
    try:
        from ee.usage.services.gateway_llm_client import _resolve_gateway_config

        base_url, api_key, mode = _resolve_gateway_config()
        return bool(base_url and api_key and mode in ("cloud", "ee"))
    except (ImportError, AttributeError, RuntimeError):
        return bool((os.getenv("AGENTCC_INTERNAL_API_KEY") or "").strip())


def _has_vertex_credentials() -> bool:
    """Return True when direct Vertex AI credentials point to a non-empty JSON object."""
    creds_path = (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    project = (os.getenv("GOOGLE_CLOUD_PROJECT") or "").strip()
    if not creds_path or not project:
        return False
    try:
        parsed = json.loads(Path(creds_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(parsed, dict) and bool(parsed)


def resolve_prompt_generate_llm_config(
    *,
    default_model_name: str = "",
    default_provider: str = DEFAULT_PLATFORM_PROVIDER,
    temperature: float = 0.2,
    max_tokens: int = ModelConfigs.VERTEX_GEMINI_3_8_FLASH.max_tokens,
    organization_id: Any = None,  # noqa: ARG001 - kept for caller compatibility; BYOK is never used
    workspace_id: Any = None,  # noqa: ARG001 - kept for caller compatibility; BYOK is never used
) -> ResolvedPromptGenerateLLM:
    """Resolve a non-empty platform model, provider, and key for prompt generation.

    Never returns an empty ``model_name`` and never reads customer BYOK keys.
    Raises ``PromptGenerateCredentialsError`` when no deployment credentials exist.
    """
    has_gateway = _has_platform_gateway()
    if _is_cloud_deployment() and not has_gateway:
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
        env_var_map = {p: env_var for p, _, env_var, _ in FALLBACK_PROVIDER_SPECS}
        env_key: str | None = None
        if not has_gateway:
            if override_provider in env_var_map:
                env_key = _lookup_env_key(env_var_map[override_provider])
                if not env_key:
                    raise PromptGenerateCredentialsError(
                        f"PROMPT_GENERATE_MODEL={override_model!r} requires "
                        f"{env_var_map[override_provider]} to be configured when "
                        "the internal AI Gateway is not enabled."
                    )
            elif override_provider == DEFAULT_PLATFORM_PROVIDER:
                if not _has_vertex_credentials():
                    raise PromptGenerateCredentialsError(
                        f"PROMPT_GENERATE_MODEL={override_model!r} requires "
                        "valid GOOGLE_APPLICATION_CREDENTIALS and "
                        "GOOGLE_CLOUD_PROJECT when the internal AI Gateway "
                        "is not enabled."
                    )
            elif override_provider == "groq":
                env_key = _lookup_env_key("GORQ_API_KEY") or _lookup_env_key(
                    "GROQ_API_KEY"
                )
                if not env_key:
                    raise PromptGenerateCredentialsError(
                        f"PROMPT_GENERATE_MODEL={override_model!r} requires "
                        "GORQ_API_KEY to be configured when the internal AI "
                        "Gateway is not enabled."
                    )
            elif override_provider == "xai":
                env_key = _lookup_env_key("XAI_API_KEY")
                if not env_key:
                    raise PromptGenerateCredentialsError(
                        f"PROMPT_GENERATE_MODEL={override_model!r} requires "
                        "XAI_API_KEY to be configured when the internal AI "
                        "Gateway is not enabled."
                    )
        return ResolvedPromptGenerateLLM(
            provider=override_provider,
            model_name=override_model,
            api_key=env_key,
            temperature=temperature,
            max_tokens=max_tokens,
            source="env_override",
        )

    # 2. Internal platform Gemini Flash default via internal gateway or Vertex creds
    if has_gateway or _has_vertex_credentials():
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

    # 3. Self-hosted Bedrock ARN fallback when no platform gateway / Vertex creds exist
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

    # 4. Self-hosted deployment environment provider keys (never org/workspace BYOK)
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
    """Resolve and attach a non-empty platform LLM configuration to ``generator``.

    Replaces ``generator.llm`` and ``generator._config`` so prompt generation
    and improvement run on FutureAGI's internal platform model and gateway
    (with ``org_id=None`` so the internal gateway key never hits org-header
    mismatches or customer BYOK routing) while keeping
    ``generator.organization_id`` populated for AI credit deduction.
    """
    from agentic_eval.core.llm.llm import LLM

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
        require_gateway=_is_cloud_deployment(),
    )
    generator.llm._disable_gateway_sdk_retries = True
    if organization_id is not None and hasattr(generator, "organization_id"):
        generator.organization_id = str(organization_id)
    return resolved
