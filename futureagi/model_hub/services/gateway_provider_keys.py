"""Bridge AI Gateway BYOK provider credentials to Prompts, Evals, and Experiments.

Keys saved in AI Gateway > Providers live in ``AgentccProviderCredential``
(encrypted with ``CredentialManager``). Prompts, Evals, and Dataset Run Prompt
historically read only ``model_hub.ApiKey``, causing providers connected in AI
Gateway to appear unavailable despite the shared-keys guarantee.

This module exposes read-only lookup helpers so ``LiteLLMModelManager`` and
evaluator provider-key resolution transparently honor active AI Gateway BYOK
credentials as a fallback when no ``ApiKey`` row exists, while preserving all
organization/workspace tenancy boundaries and credential-masking invariants.
"""

from __future__ import annotations

import json
import os
from typing import Any

import structlog

from tfc.middleware.workspace_context import get_current_workspace

logger = structlog.get_logger(__name__)

# Map model_hub / LiteLLM provider identifiers to candidate AgentccProviderCredential
# provider_name values (lowercased). Order reflects lookup preference.
_MODEL_HUB_TO_GATEWAY_PROVIDERS: dict[str, tuple[str, ...]] = {
    "openai": ("openai",),
    "anthropic": ("anthropic",),
    "openrouter": ("openrouter",),
    "azure": ("azure",),
    "gemini": ("gemini", "google"),
    "vertex_ai": ("vertex", "vertex_ai", "google"),
    "bedrock": ("bedrock", "aws_bedrock", "aws_bedrock_anthropic"),
    "cohere": ("cohere",),
    "cohere_chat": ("cohere",),
    "groq": ("groq",),
    "mistral": ("mistral",),
    "codestral": ("mistral",),
    "deepseek": ("deepseek",),
    "together_ai": ("together", "together_ai"),
    "fireworks_ai": ("fireworks", "fireworks_ai"),
    "deepinfra": ("deepinfra",),
    "perplexity": ("perplexity",),
    "cerebras": ("cerebras",),
    "xai": ("xai",),
    "huggingface": ("huggingface",),
    "anyscale": ("anyscale",),
    "replicate": ("replicate",),
    "deepgram": ("deepgram",),
    "cartesia": ("cartesia",),
}

_GATEWAY_TO_MODEL_HUB_PROVIDERS: dict[str, tuple[str, ...]] = {}
for _mh_prov, _gw_provs in _MODEL_HUB_TO_GATEWAY_PROVIDERS.items():
    for _gw in _gw_provs:
        _GATEWAY_TO_MODEL_HUB_PROVIDERS[_gw] = (
            *_GATEWAY_TO_MODEL_HUB_PROVIDERS.get(_gw, ()),
            _mh_prov,
        )

_PLATFORM_SECRET_ENV_VARS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "XAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "MISTRAL_API_KEY",
    "GROQ_API_KEY",
    "COHERE_API_KEY",
    "PERPLEXITYAI_API_KEY",
    "TOGETHERAI_API_KEY",
    "FIREWORKS_AI_API_KEY",
    "AZURE_API_KEY",
    "AWS_SECRET_ACCESS_KEY",
    "INTEGRATION_ENCRYPTION_KEY",
    "SECRET_KEY",
)


def _canonical_gateway_name(provider_name: str | None) -> str:
    if not isinstance(provider_name, str):
        return ""
    cleaned = provider_name.strip().lower()
    if "_org_" in cleaned:
        cleaned = cleaned.partition("_org_")[0]
    return cleaned


def is_platform_secret_value(candidate: str | None) -> bool:
    """Return True if ``candidate`` matches a platform secret env var value."""
    if not isinstance(candidate, str):
        return False
    cleaned = candidate.strip()
    if not cleaned:
        return False
    for var in _PLATFORM_SECRET_ENV_VARS:
        val = os.getenv(var)
        if val and val.strip() == cleaned:
            return True
    return False


def _workspace_allowed_for_org(organization_id: Any, workspace_id: Any) -> bool:
    """Verify workspace scope matches ambient context and belongs to the org."""
    if not organization_id:
        return False
    if not workspace_id:
        return True
    current_ws = get_current_workspace()
    if current_ws is not None and (
        str(current_ws.pk) != str(workspace_id)
        or str(current_ws.organization_id) != str(organization_id)
    ):
        return False
    from accounts.models.workspace import Workspace

    return Workspace.objects.filter(
        pk=workspace_id,
        organization_id=organization_id,
        is_active=True,
        deleted=False,
    ).exists()


def _active_gateway_credentials(organization_id: Any, workspace_id: Any = None):
    """Return active ``AgentccProviderCredential`` rows visible to the caller scope."""
    if not organization_id:
        return []
    if workspace_id and not _workspace_allowed_for_org(organization_id, workspace_id):
        return []
    try:
        from agentcc.models.provider_credential import AgentccProviderCredential
    except ImportError:
        return []

    base_qs = AgentccProviderCredential.no_workspace_objects.filter(
        organization_id=organization_id,
        is_active=True,
        deleted=False,
    )
    if workspace_id:
        ws_rows = list(base_qs.filter(workspace_id=workspace_id))
        org_rows = list(base_qs.filter(workspace_id__isnull=True))
        # Workspace-scoped rows take precedence over org-level rows.
        seen: set[str] = set()
        merged = []
        for row in (*ws_rows, *org_rows):
            key = _canonical_gateway_name(row.provider_name)
            if key and key not in seen:
                seen.add(key)
                merged.append(row)
        return merged
    return list(base_qs.filter(workspace_id__isnull=True))


def _decrypt_gateway_credentials(cred) -> dict[str, Any] | None:
    raw = getattr(cred, "encrypted_credentials", None)
    if not raw:
        return None
    try:
        from integrations.services.credentials import CredentialManager

        decrypted = CredentialManager().decrypt(bytes(raw))
    except (ImportError, ValueError, TypeError, RuntimeError):
        logger.warning(
            "gateway_provider_credential_decrypt_failed",
            credential_id=str(getattr(cred, "id", "")),
            provider_name=getattr(cred, "provider_name", ""),
        )
        return None
    return decrypted if isinstance(decrypted, dict) else None


def _extract_model_hub_credential(
    provider: str,
    cred,
    decrypted: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    """Convert a decrypted gateway credential dict into ``(plain_key, config_json)``."""
    extra = (
        cred.extra_config
        if isinstance(getattr(cred, "extra_config", None), dict)
        else {}
    )

    if provider == "bedrock":
        access_key = (
            decrypted.get("aws_access_key_id") or decrypted.get("access_key") or ""
        ).strip()
        secret_key = (
            decrypted.get("aws_secret_access_key") or decrypted.get("secret_key") or ""
        ).strip()
        if not (access_key and secret_key):
            return None, None
        cfg: dict[str, Any] = {
            "aws_access_key_id": access_key,
            "aws_secret_access_key": secret_key,
        }
        region = (
            decrypted.get("aws_region")
            or decrypted.get("region")
            or extra.get("aws_region")
            or extra.get("region")
            or ""
        )
        if isinstance(region, str) and region.strip():
            cfg["aws_region_name"] = region.strip()
        session_token = decrypted.get("aws_session_token")
        if isinstance(session_token, str) and session_token.strip():
            cfg["aws_session_token"] = session_token.strip()
        return None, cfg

    if provider == "vertex_ai":
        sa_raw = decrypted.get("service_account_json")
        if not sa_raw:
            return None, None
        if isinstance(sa_raw, dict):
            sa_str = json.dumps(sa_raw)
        elif isinstance(sa_raw, str) and sa_raw.strip():
            sa_str = sa_raw.strip()
        else:
            return None, None
        cfg = {"vertex_credentials": sa_str}
        project = (
            decrypted.get("gcp_project")
            or decrypted.get("project_id")
            or extra.get("gcp_project")
            or extra.get("project_id")
        )
        location = (
            decrypted.get("gcp_location")
            or decrypted.get("location")
            or extra.get("gcp_location")
            or extra.get("location")
        )
        if isinstance(project, str) and project.strip():
            cfg["vertex_project"] = project.strip()
        if isinstance(location, str) and location.strip():
            cfg["vertex_location"] = location.strip()
        return None, cfg

    if provider == "azure":
        api_key = (decrypted.get("api_key") or "").strip()
        if not api_key:
            return None, None
        base_url = (getattr(cred, "base_url", "") or "").strip()
        api_version = extra.get("api_version") or extra.get("apiVersion") or ""
        if base_url:
            cfg = {"api_key": api_key, "api_base": base_url}
            if isinstance(api_version, str) and api_version.strip():
                cfg["api_version"] = api_version.strip()
            return None, cfg
        return api_key, None

    api_key = decrypted.get("api_key")
    if isinstance(api_key, str) and api_key.strip():
        return api_key.strip(), None
    return None, None


def lookup_gateway_provider_credential(
    organization_id: Any,
    provider: str | None,
    workspace_id: Any = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Look up an active AI Gateway BYOK credential for ``provider``.

    Returns ``(plain_key, config_json)`` with at most one non-None entry, or
    ``(None, None)`` when no matching active gateway credential exists.
    """
    if not organization_id or not isinstance(provider, str) or not provider.strip():
        return None, None
    mh_provider = provider.strip().lower()
    gw_candidates = _MODEL_HUB_TO_GATEWAY_PROVIDERS.get(mh_provider, (mh_provider,))

    rows = _active_gateway_credentials(organization_id, workspace_id=workspace_id)
    if not rows:
        return None, None

    by_name = {_canonical_gateway_name(r.provider_name): r for r in rows}
    for candidate in gw_candidates:
        cred = by_name.get(candidate)
        if cred is None:
            continue
        decrypted = _decrypt_gateway_credentials(cred)
        if not decrypted:
            continue
        plain_key, config_json = _extract_model_hub_credential(
            mh_provider, cred, decrypted
        )
        if plain_key or config_json:
            return plain_key, config_json
    return None, None


def lookup_model_hub_provider_key(
    organization_id: Any,
    provider: str | None,
    workspace_id: Any = None,
) -> str | None:
    """Look up an active ``model_hub.ApiKey`` plain key for ``provider``."""
    if not organization_id or not isinstance(provider, str) or not provider.strip():
        return None
    if workspace_id and not _workspace_allowed_for_org(organization_id, workspace_id):
        return None
    try:
        from model_hub.models.api_key import ApiKey
    except ImportError:
        return None

    mh_provider = provider.strip().lower()
    base_qs = ApiKey.no_workspace_objects.filter(
        organization_id=organization_id,
        provider__iexact=mh_provider,
        deleted=False,
    )
    entry = None
    if workspace_id:
        entry = base_qs.filter(workspace_id=workspace_id).first()
    if entry is None:
        entry = base_qs.filter(workspace_id__isnull=True).first()
    if entry is None:
        return None
    actual = getattr(entry, "actual_key", None)
    if isinstance(actual, str) and actual.strip():
        return actual.strip()
    return None
