"""Bridge AI Gateway BYOK provider credentials to Prompts, Evals, and Experiments.

Keys saved in AI Gateway > Providers live in ``AgentccProviderCredential``
(encrypted with ``CredentialManager``). Prompts, Evals, and Dataset Run Prompt
historically read only ``model_hub.ApiKey``, causing providers connected in AI
Gateway to appear unavailable despite the shared-keys guarantee.

This module exposes read-only lookup and discovery helpers so ``LiteLLMModelManager``
and model-hub availability views transparently honor active AI Gateway BYOK
credentials as a fallback when no ``ApiKey`` row exists, while preserving all
organization/workspace tenancy boundaries and credential-masking invariants.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.db.models import Q

from model_hub.utils.model_endpoints import (
    assert_model_config_endpoints_allowed,
    refuse_platform_values,
)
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

# Reverse map from canonical gateway provider_name to model_hub provider names.
_GATEWAY_TO_MODEL_HUB_PROVIDERS: dict[str, tuple[str, ...]] = {}
for _mh_prov, _gw_provs in _MODEL_HUB_TO_GATEWAY_PROVIDERS.items():
    for _gw in _gw_provs:
        _GATEWAY_TO_MODEL_HUB_PROVIDERS[_gw] = (
            *_GATEWAY_TO_MODEL_HUB_PROVIDERS.get(_gw, ()),
            _mh_prov,
        )

# The vendor's own public hosts, by model_hub provider: where a direct call goes
# when it names no base URL. A gateway key saved for any other host is returned
# with that host (``_custom_api_base``), never as a bare key.
_VENDOR_HOSTS: dict[str, frozenset[str]] = {
    "openai": frozenset({"api.openai.com"}),
    "anthropic": frozenset({"api.anthropic.com"}),
    "openrouter": frozenset({"openrouter.ai"}),
    "gemini": frozenset({"generativelanguage.googleapis.com"}),
    "cohere": frozenset({"api.cohere.com", "api.cohere.ai"}),
    "cohere_chat": frozenset({"api.cohere.com", "api.cohere.ai"}),
    "groq": frozenset({"api.groq.com"}),
    "mistral": frozenset({"api.mistral.ai"}),
    "codestral": frozenset({"api.mistral.ai", "codestral.mistral.ai"}),
    "deepseek": frozenset({"api.deepseek.com"}),
    "together_ai": frozenset({"api.together.ai", "api.together.xyz"}),
    "fireworks_ai": frozenset({"api.fireworks.ai"}),
    "deepinfra": frozenset({"api.deepinfra.com"}),
    "perplexity": frozenset({"api.perplexity.ai"}),
    "cerebras": frozenset({"api.cerebras.ai"}),
    "xai": frozenset({"api.x.ai"}),
    "huggingface": frozenset(
        {"router.huggingface.co", "huggingface.co", "api-inference.huggingface.co"}
    ),
    "anyscale": frozenset({"api.endpoints.anyscale.com"}),
    "replicate": frozenset({"api.replicate.com"}),
    "deepgram": frozenset({"api.deepgram.com"}),
    "cartesia": frozenset({"api.cartesia.ai"}),
    "typesafe": frozenset({"api.typesafe.ai"}),
}

_OPENROUTER_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._:@+-]+$")
_DIRECT_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")

# Canonical model_hub provider -> (api_key_name, prefix_in_catalog_or_None)
# OpenAI and Anthropic catalog IDs are unprefixed (e.g. "gpt-6.2-astra",
# "claude-opus-5-5"); other LiteLLM providers carry "<provider>/".
_DISCOVERY_PROVIDER_SPECS: dict[str, tuple[str, str | None]] = {
    "openai": ("OPENAI_API_KEY", None),
    "anthropic": ("ANTHROPIC_API_KEY", None),
    "gemini": ("GEMINI_API_KEY", "gemini/"),
    "vertex_ai": ("VERTEX_AI_CREDENTIALS", "vertex_ai/"),
    "xai": ("XAI_API_KEY", "xai/"),
    "deepseek": ("DEEPSEEK_API_KEY", "deepseek/"),
    "mistral": ("MISTRAL_API_KEY", "mistral/"),
    "groq": ("GROQ_API_KEY", "groq/"),
    "cohere": ("COHERE_API_KEY", "cohere/"),
    "perplexity": ("PERPLEXITYAI_API_KEY", "perplexity/"),
    "together_ai": ("TOGETHERAI_API_KEY", "together_ai/"),
    "fireworks_ai": ("FIREWORKS_AI_API_KEY", "fireworks_ai/"),
    "cerebras": ("CEREBRAS_API_KEY", "cerebras/"),
    "deepinfra": ("DEEPINFRA_API_KEY", "deepinfra/"),
    "bedrock": ("AWS_ACCESS_KEY_ID", "bedrock/"),
    "azure": ("AZURE_API_KEY", "azure/"),
    "openrouter": ("OPENROUTER_API_KEY", "openrouter/"),
}

# Preferred model_hub provider when a gateway credential maps to multiple
# model_hub aliases (e.g. gateway "google" -> Gemini API unless Vertex SA JSON).
_GATEWAY_PRIMARY_DISCOVERY_PROVIDER: dict[str, str] = {
    "openai": "openai",
    "anthropic": "anthropic",
    "openrouter": "openrouter",
    "gemini": "gemini",
    "google": "gemini",
    "vertex": "vertex_ai",
    "vertex_ai": "vertex_ai",
    "xai": "xai",
    "deepseek": "deepseek",
    "mistral": "mistral",
    "groq": "groq",
    "cohere": "cohere",
    "perplexity": "perplexity",
    "together": "together_ai",
    "together_ai": "together_ai",
    "fireworks": "fireworks_ai",
    "fireworks_ai": "fireworks_ai",
    "cerebras": "cerebras",
    "deepinfra": "deepinfra",
    "bedrock": "bedrock",
    "aws_bedrock": "bedrock",
    "aws_bedrock_anthropic": "bedrock",
    "azure": "azure",
}

_NON_USABLE_ROUTE_TOKENS = (
    "embedding",
    "text-embedding",
    "moderation",
    "rerank",
    "babbage",
    "davinci",
    "realtime",
    "audio-preview",
)


def _canonical_gateway_name(provider_name: str | None) -> str:
    if not isinstance(provider_name, str):
        return ""
    cleaned = provider_name.strip().lower()
    if "_org_" in cleaned:
        cleaned = cleaned.partition("_org_")[0]
    return cleaned


def _mask_secret_display(secret: str | None) -> str | None:
    if not isinstance(secret, str):
        return None
    val = secret.strip()
    if not val:
        return None
    if len(val) <= 8:
        return "****"
    return f"{val[:4]}...{val[-4:]}"


def _is_valid_uuid(value: Any) -> bool:
    if isinstance(value, uuid.UUID):
        return True
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        uuid.UUID(value.strip())
    except ValueError:
        return False
    return True


def _workspace_allowed_for_org(organization_id: Any, workspace_id: Any) -> bool:
    """Verify workspace scope matches ambient context and belongs to the org."""
    if not organization_id or not _is_valid_uuid(organization_id):
        return False
    if not workspace_id:
        return True
    if not _is_valid_uuid(workspace_id):
        return False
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
    if not organization_id or not _is_valid_uuid(organization_id):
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
    except Exception:  # noqa: BLE001 - credential decryption boundary degrades gracefully on corrupt ciphertext
        logger.warning(
            "gateway_provider_credential_decrypt_failed",
            credential_id=str(getattr(cred, "id", "")),
            provider_name=getattr(cred, "provider_name", ""),
        )
        return None
    return decrypted if isinstance(decrypted, dict) else None


def _is_vendor_host(provider: str, base_url: str) -> bool:
    """Whether ``base_url`` is ``provider``'s own public address."""
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").rstrip(".").lower()
    return port in (None, 443) and host in _VENDOR_HOSTS.get(provider, frozenset())


def _custom_api_base(provider: str, cred) -> str | None:
    """The base URL a direct call with this gateway key must use, or None when
    the key was saved for the vendor's own address.

    The gateway joins ``base_url`` + path prefix + route, while LiteLLM and the
    provider SDKs take one base that already holds the version segment, so the
    same address is spelled the way they read it.
    """
    raw_base = getattr(cred, "base_url", None)
    base = raw_base.strip().rstrip("/") if isinstance(raw_base, str) else ""
    if not base or _is_vendor_host(provider, base):
        return None
    if provider == "anthropic":
        # The SDK and LiteLLM add /v1/messages themselves.
        return base.removesuffix("/v1")
    if provider == "gemini":
        if base.endswith(("/v1beta", "/v1")):
            return base
        return f"{base}/v1beta"
    from agentcc.serializers.provider_credential import (
        normalized_api_path_prefix,
        stated_api_path_prefix,
    )

    prefix = normalized_api_path_prefix(
        stated_api_path_prefix(getattr(cred, "extra_config", None))
    )
    return base if not prefix or base.endswith(prefix) else f"{base}{prefix}"


def is_custom_base_url(provider: str, cred) -> bool:
    """Whether a gateway row's key was saved for an address other than the
    vendor's own, so it must not be used as a bare key."""
    return _custom_api_base(provider, cred) is not None


def split_custom_endpoint(credential: Any) -> tuple[Any, str | None]:
    """``(plain_key, api_base)`` of a gateway key saved for a custom base URL,
    else ``(credential, None)`` unchanged (a plain key, or cloud settings)."""
    if isinstance(credential, dict) and set(credential) == {"api_key", "api_base"}:
        return credential["api_key"], credential["api_base"]
    return credential, None


def _extract_model_hub_credential(
    provider: str,
    cred,
    decrypted: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    """Convert a decrypted gateway credential dict into ``(plain_key, config_json)``.

    A plain key is only ever one for the vendor's own address. A key saved for
    another base URL is ``{"api_key", "api_base"}``, so that a caller which can
    only use a bare key finds none instead of sending it to the vendor.
    """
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
            refuse_platform_values(cfg)
            assert_model_config_endpoints_allowed(cfg, allow_unresolvable=True)
            return None, cfg
        refuse_platform_values(api_key)
        return api_key, None

    api_key = decrypted.get("api_key")
    if isinstance(api_key, str) and api_key.strip():
        api_base = _custom_api_base(provider, cred)
        if api_base:
            return None, {"api_key": api_key.strip(), "api_base": api_base}
        return api_key.strip(), None
    return None, None


def _usable_model_hub_credential(
    provider: str, cred, decrypted: dict[str, Any]
) -> tuple[str | None, dict[str, Any] | None]:
    """``_extract_model_hub_credential`` for a listing: a row whose saved
    settings are refused counts as no credential, and never fails the list."""
    try:
        return _extract_model_hub_credential(provider, cred, decrypted)
    except ValueError as exc:
        logger.warning(
            "gateway_provider_credential_refused",
            credential_id=str(getattr(cred, "id", "")),
            provider_name=getattr(cred, "provider_name", ""),
            error_type=type(exc).__name__,
        )
        return None, None


def lookup_gateway_provider_credential(
    organization_id: Any,
    provider: str | None,
    workspace_id: Any = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Look up an active AI Gateway BYOK credential for ``provider``.

    Returns ``(plain_key, config_json)`` with at most one non-None entry, or
    ``(None, None)`` when no matching active gateway credential exists. A key
    saved with a custom base URL is ``config_json`` (``api_key`` + ``api_base``):
    code that only takes a bare key must treat it as no key.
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


def lookup_model_hub_provider_key(
    organization_id: Any,
    provider: str | None,
    workspace_id: Any = None,
) -> str | None:
    """Look up an active ``model_hub.ApiKey`` plain key for ``provider``."""
    if not organization_id or not isinstance(provider, str) or not provider.strip():
        return None
    try:
        uuid.UUID(str(organization_id))
        if workspace_id is not None and workspace_id != "":
            uuid.UUID(str(workspace_id))
    except (ValueError, TypeError, AttributeError):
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


def get_gateway_provider_names(
    organization_id: Any,
    workspace_id: Any = None,
) -> set[str]:
    """Return the set of model_hub provider names backed by active gateway BYOK keys."""
    rows = _active_gateway_credentials(organization_id, workspace_id=workspace_id)
    if not rows:
        return set()

    providers: set[str] = set()
    for cred in rows:
        gw_name = _canonical_gateway_name(cred.provider_name)
        if not gw_name:
            continue
        decrypted = _decrypt_gateway_credentials(cred)
        if not decrypted:
            continue
        candidate_mh = _GATEWAY_TO_MODEL_HUB_PROVIDERS.get(gw_name, (gw_name,))
        for mh_provider in candidate_mh:
            plain_key, config_json = _usable_model_hub_credential(
                mh_provider, cred, decrypted
            )
            if plain_key or config_json:
                providers.add(mh_provider)
    return providers


def get_configured_gateway_provider_names(
    organization_id: Any,
    workspace_id: Any = None,
) -> set[str]:
    """Return model_hub provider names with an active gateway credential row in
    scope, including rows that fail to decrypt or lack usable fields.

    For gateway provider names that map to multiple model_hub aliases (such as
    ``google`` -> ``gemini`` / ``vertex_ai``), a credential that extracts
    cleanly for one or more mapped providers is attributed only to those usable
    providers so a healthy Gemini API key does not block ``vertex_ai`` and a
    healthy Vertex service account does not block ``gemini``. Only when a row
    cannot be decrypted or yields no usable credential for any mapped provider
    are all of its mapped providers reported as configured.
    """
    rows = _active_gateway_credentials(organization_id, workspace_id=workspace_id)
    if not rows:
        return set()

    providers: set[str] = set()
    for cred in rows:
        gw_name = _canonical_gateway_name(cred.provider_name)
        if not gw_name:
            continue
        candidate_mh = _GATEWAY_TO_MODEL_HUB_PROVIDERS.get(gw_name, (gw_name,))
        decrypted = _decrypt_gateway_credentials(cred)
        if decrypted:
            usable_mh = [
                mh_provider
                for mh_provider in candidate_mh
                if any(_usable_model_hub_credential(mh_provider, cred, decrypted))
            ]
            if usable_mh:
                providers.update(usable_mh)
                continue
        providers.update(candidate_mh)
    return providers


def _ambient_workspace_id(organization_id: Any) -> Any:
    """The current request's workspace when it is one of ``organization_id``'s."""
    workspace = get_current_workspace()
    if workspace is None or str(workspace.organization_id) != str(organization_id):
        return None
    return workspace.pk


def gateway_provider_connected(
    organization_id: Any, provider: str, workspace_id: Any = None
) -> bool:
    """Whether a run in this scope finds an AI Gateway key for ``provider``.
    Without ``workspace_id``, the current request's workspace is the scope."""
    scope = workspace_id or _ambient_workspace_id(organization_id)
    return provider in get_gateway_provider_names(organization_id, workspace_id=scope)


def lookup_gateway_vendor_key(
    organization_id: Any, provider: str, workspace_id: Any = None
) -> str | None:
    """The AI Gateway key for callers that only reach the vendor's own address
    (embeddings, the Hugging Face Hub). A key saved for a custom base URL is
    not one of theirs. Without ``workspace_id``, the current request's
    workspace is the scope."""
    scope = workspace_id or _ambient_workspace_id(organization_id)
    plain_key, _ = lookup_gateway_provider_credential(
        organization_id, provider, workspace_id=scope
    )
    return plain_key


def get_gateway_provider_summaries(
    organization_id: Any,
    workspace_id: Any = None,
) -> dict[str, dict[str, Any]]:
    """Return masked summaries for active gateway BYOK providers (safe for UI status)."""
    rows = _active_gateway_credentials(organization_id, workspace_id=workspace_id)
    if not rows:
        return {}

    summaries: dict[str, dict[str, Any]] = {}
    for cred in rows:
        gw_name = _canonical_gateway_name(cred.provider_name)
        if not gw_name:
            continue
        decrypted = _decrypt_gateway_credentials(cred)
        if not decrypted:
            continue
        candidate_mh = _GATEWAY_TO_MODEL_HUB_PROVIDERS.get(gw_name, (gw_name,))
        for mh_provider in candidate_mh:
            if mh_provider in summaries:
                continue
            plain_key, config_json = _usable_model_hub_credential(
                mh_provider, cred, decrypted
            )
            if plain_key:
                masked: Any = _mask_secret_display(plain_key)
            elif config_json:
                masked = {
                    k: _mask_secret_display(v) if isinstance(v, str) else "****"
                    for k, v in config_json.items()
                }
            else:
                continue
            summaries[mh_provider] = {
                "id": str(cred.id),
                "masked_key": masked,
                "configuration_error": None,
                "source": "gateway",
                # False when the key only works at a custom base URL (or is a
                # cloud provider's settings), so it can't be used as a bare key.
                "plain_key": bool(plain_key),
            }
    return summaries


def _normalize_exclude_providers(exclude_providers: Any) -> set[str]:
    if not exclude_providers:
        return set()
    if isinstance(exclude_providers, str):
        val = exclude_providers.strip().lower()
        return {val} if val else set()
    return {
        str(p).strip().lower()
        for p in exclude_providers
        if isinstance(p, str) and p.strip()
    }


def _classify_discovered_mode(raw_id: str) -> str | None:
    """Return usable LiteLLM catalog mode or None for non-interactive/unusable routes."""
    lower = raw_id.lower()
    if lower.endswith(":batch") or ":batch:" in lower:
        return None
    if any(tok in lower for tok in _NON_USABLE_ROUTE_TOKENS):
        return None
    tail = lower.rsplit("/", 1)[-1]
    if tail.startswith("whisper") or "transcribe" in tail:
        return "stt"
    if tail.startswith("tts-") or tail.endswith("-tts") or "-tts-" in tail:
        return "tts"
    if (
        tail.startswith(("dall-e", "gpt-image", "imagen-"))
        or tail.endswith("-flash-image")
        or "-image-generation" in tail
    ):
        return "image_generation"
    return "chat"


def _normalize_discovered_model_name(
    mh_provider: str,
    prefix: str | None,
    raw_id: str,
) -> str | None:
    cleaned = raw_id.strip()
    if not cleaned:
        return None
    if mh_provider == "openrouter":
        if cleaned.startswith("openrouter/"):
            inner = cleaned[len("openrouter/") :]
            model_name = cleaned
        else:
            inner = cleaned
            model_name = f"openrouter/{inner}"
        if not _OPENROUTER_MODEL_ID_RE.match(inner):
            return None
        return model_name

    if not _DIRECT_MODEL_ID_RE.match(cleaned):
        return None

    if mh_provider == "openai":
        if cleaned.startswith("openai/"):
            cleaned = cleaned[len("openai/") :]
        return cleaned or None

    if mh_provider == "anthropic":
        if cleaned.startswith("anthropic/"):
            cleaned = cleaned[len("anthropic/") :]
        return cleaned or None

    if mh_provider == "gemini":
        for strip_prefix in ("gemini/", "google/", "models/"):
            if cleaned.startswith(strip_prefix):
                cleaned = cleaned[len(strip_prefix) :]
        return f"gemini/{cleaned}" if cleaned else None

    if mh_provider == "vertex_ai":
        if cleaned.startswith("vertex_ai/"):
            return cleaned
        if cleaned.startswith("google/"):
            cleaned = cleaned[len("google/") :]
        return f"vertex_ai/{cleaned}" if cleaned else None

    if mh_provider == "xai":
        for strip_prefix in ("xai/", "x-ai/"):
            if cleaned.startswith(strip_prefix):
                cleaned = cleaned[len(strip_prefix) :]
        return f"xai/{cleaned}" if cleaned else None

    if mh_provider == "mistral":
        for strip_prefix in ("mistral/", "mistralai/"):
            if cleaned.startswith(strip_prefix):
                cleaned = cleaned[len(strip_prefix) :]
        return f"mistral/{cleaned}" if cleaned else None

    if mh_provider == "bedrock":
        if cleaned.startswith(("bedrock/", "us.", "eu.", "global.")):
            return cleaned
        return f"bedrock/{cleaned}"

    if prefix and not cleaned.startswith(prefix):
        return f"{prefix}{cleaned}"
    return cleaned


def _active_model_hub_native_keys(
    organization_id: Any, workspace_id: Any = None
) -> list[Any]:
    """Return active Model Hub native ApiKey rows for an org (used when a
    workspace connects native keys in Model Hub without an AI Gateway credential)."""
    if not organization_id:
        return []
    try:
        from model_hub.models.api_key import ApiKey

        qs = ApiKey.objects.filter(organization_id=organization_id)
        if workspace_id:
            qs = qs.filter(Q(workspace_id=workspace_id) | Q(workspace_id__isnull=True))
        return list(qs.only("id", "provider", "key", "config_json"))
    except Exception:  # noqa: BLE001 - optional catalog discovery boundary returns empty list on DB error
        return []


def _organization_wide_key_providers(organization_id: Any) -> set[str]:
    """Providers with an organization-wide native key (no workspace). Calls in
    every workspace fall back to it, but ``ApiKey.objects`` leaves it out
    outside the default workspace."""
    try:
        from model_hub.models.api_key import ApiKey

        names = ApiKey.no_workspace_objects.filter(
            organization_id=organization_id, workspace_id__isnull=True
        ).values_list("provider", flat=True)
        return {str(name or "").strip().lower() for name in names}
    except Exception:  # noqa: BLE001 - optional catalog discovery boundary returns no name on DB error
        return set()


def _extract_models_list_from_api_key(row: Any) -> tuple[list[Any], bool]:
    # A saved ApiKey row encrypts every string in config_json; read the
    # decrypted discovery it exposes.
    discovered = getattr(row, "discovered_models", None)
    if isinstance(discovered, tuple) and len(discovered) == 2:
        models_list, authoritative = discovered
        if isinstance(models_list, list):
            return models_list, bool(authoritative)
    raw_cfg = getattr(row, "actual_json", None) or getattr(row, "config_json", None)
    cfg = None
    if isinstance(raw_cfg, dict):
        cfg = raw_cfg
    elif isinstance(raw_cfg, str) and raw_cfg.strip():
        try:
            parsed = json.loads(raw_cfg)
            if isinstance(parsed, dict):
                cfg = parsed
        except (ValueError, TypeError):
            cfg = None
    if not cfg:
        return [], False
    models_list = cfg.get("models_list") or cfg.get("discovered_models")
    if not isinstance(models_list, list):
        return [], False
    return models_list, bool(cfg.get("models_catalog_authoritative", False))


# Where a successful provider model listing is stored. A gateway
# credential keeps it in extra_config, apart from models_list (the routing
# selection pushed to the gateway); a Model Hub ApiKey keeps it in config_json
# (see model_hub.models.api_key.DISCOVERY_CONFIG_KEYS).
DISCOVERED_MODELS_EXTRA_KEY = "discovered_models"
MODELS_CATALOG_AUTHORITATIVE_KEY = "models_catalog_authoritative"
DISCOVERY_EXTRA_CONFIG_KEYS = frozenset(
    {DISCOVERED_MODELS_EXTRA_KEY, MODELS_CATALOG_AUTHORITATIVE_KEY}
)
_MAX_RECORDED_MODELS = 2000
_MAX_RECORDED_MODEL_ID_LENGTH = 256


def _recordable_model_ids(models: Any) -> list[str]:
    if not isinstance(models, (list, tuple)):
        return []
    ids: list[str] = []
    seen: set[str] = set()
    for item in models:
        raw = item.get("id") if isinstance(item, dict) else item
        if not isinstance(raw, str):
            continue
        model_id = raw.strip()
        if (
            not model_id
            or len(model_id) > _MAX_RECORDED_MODEL_ID_LENGTH
            or model_id in seen
        ):
            continue
        if len(ids) >= _MAX_RECORDED_MODELS:
            # More ids than are kept: a cut-down list is not the catalog, and
            # stored as one it would hide the ids past the cap.
            return []
        seen.add(model_id)
        ids.append(model_id)
    return ids


def record_discovery_result(target: Any, models: Any) -> bool:
    """Store a provider model listing on the credential it was made with.

    ``target`` is an AI Gateway ``ProviderCredential`` or a Model Hub
    ``ApiKey``. Only a successful, non-empty listing is stored, and storing it
    marks that credential's catalog authoritative, so bundled ids the provider
    no longer lists are hidden from new choices for that provider. An empty
    listing returns False and leaves what was stored as it is; callers do not
    call this for a failed listing. Returns whether anything was stored.
    """
    ids = _recordable_model_ids(models)
    if not ids or target is None or getattr(target, "pk", None) is None:
        return False
    record = getattr(target, "record_discovered_models", None)
    if callable(record):
        record(ids)
        return True
    if not hasattr(target, "extra_config"):
        return False
    extra = dict(target.extra_config) if isinstance(target.extra_config, dict) else {}
    extra[DISCOVERED_MODELS_EXTRA_KEY] = ids
    extra[MODELS_CATALOG_AUTHORITATIVE_KEY] = True
    type(target)._base_manager.filter(pk=target.pk).update(extra_config=extra)
    target.extra_config = extra
    return True


def clear_discovery_result(extra_config: Any) -> Any:
    """``extra_config`` without a stored listing, for a credential whose
    destination (base URL or API format) changed, so its old catalog no
    longer describes it."""
    if not isinstance(extra_config, dict):
        return extra_config
    return {
        k: v for k, v in extra_config.items() if k not in DISCOVERY_EXTRA_CONFIG_KEYS
    }


def refresh_native_key_discovery(api_key: Any) -> bool:
    """List the models a saved Model Hub native key (OpenAI, Anthropic,
    Google/Gemini) can use and store them on the key. A failed or empty
    listing stores nothing and keeps any earlier listing. Never raises."""
    from model_hub.utils.provider_key_probe import (
        ProviderModelListingError,
        list_provider_models,
        supports_provider_model_listing,
    )

    provider = getattr(api_key, "provider", None)
    if api_key is None or not supports_provider_model_listing(provider):
        return False
    try:
        models = list_provider_models(provider, getattr(api_key, "actual_key", None))
    except ProviderModelListingError as exc:
        logger.warning(
            "native_key_model_discovery_failed",
            provider=str(provider),
            reason=str(exc),
        )
        return False
    except Exception as exc:  # noqa: BLE001 - discovery must never fail a key save
        logger.warning(
            "native_key_model_discovery_failed",
            provider=str(provider),
            error_type=type(exc).__name__,
        )
        return False
    try:
        return record_discovery_result(api_key, models)
    except Exception as exc:  # noqa: BLE001 - discovery must never fail a key save
        logger.warning(
            "native_key_model_discovery_not_saved",
            provider=str(provider),
            error_type=type(exc).__name__,
        )
        return False


def get_discovered_models_snapshot(
    organization_id: Any,
    workspace_id: Any = None,
    *,
    exclude_providers: Any = None,
    providers: tuple[str, ...] | set[str] | list[str] | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Return ``(discovered_entries, authoritative_providers)`` from both AI
    Gateway credentials and Model Hub native keys.

    A provider is marked authoritative (superseding stale bundled entries for
    that provider) only when a credential explicitly sets
    ``models_catalog_authoritative=True`` (on the row or in its
    ``extra_config``) and adds at least one valid discovered ID. The number of
    saved IDs alone never makes a provider authoritative: a hand-entered list
    is a selection, not the provider's full catalog.
    """
    rows = _active_gateway_credentials(organization_id, workspace_id=workspace_id)
    native_rows = _active_model_hub_native_keys(
        organization_id, workspace_id=workspace_id
    )
    if not rows and not native_rows:
        return [], set()

    excluded = _normalize_exclude_providers(exclude_providers)
    allowed_providers = (
        {str(p).strip().lower() for p in providers if p} if providers else None
    )

    from agentic_eval.core_evals.run_prompt import (
        available_models as _available_models_mod,
    )
    from agentic_eval.core_evals.run_prompt import (
        litellm_models as _litellm_models_mod,
    )
    from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

    vertex_ai_sdk_available = getattr(
        _available_models_mod, "vertex_ai_sdk_available", lambda: False
    )
    vertex_model_requires_sdk = getattr(
        _available_models_mod,
        "vertex_model_requires_sdk",
        lambda *_args, **_kwargs: False,
    )
    RETIRED_MODEL_IDS: frozenset[str] = getattr(
        _litellm_models_mod, "RETIRED_MODEL_IDS", frozenset()
    )

    has_vertex_sdk = vertex_ai_sdk_available()
    retired_lower = {m.lower() for m in RETIRED_MODEL_IDS}

    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    authoritative_providers: set[str] = set()
    provider_counts: dict[str, int] = {}

    def _collect(mh_provider: str, models_list: list[Any], explicit_auth: bool) -> None:
        if not mh_provider or mh_provider in excluded:
            return
        if allowed_providers is not None and mh_provider not in allowed_providers:
            return
        spec = _DISCOVERY_PROVIDER_SPECS.get(mh_provider)
        if spec is None:
            return
        api_key_name, prefix = spec
        added_for_cred = 0
        for item in models_list:
            raw_id = item.get("id") if isinstance(item, dict) else item
            if not isinstance(raw_id, str):
                continue
            mode = _classify_discovered_mode(raw_id.strip())
            if mode is None:
                continue
            model_name = _normalize_discovered_model_name(mh_provider, prefix, raw_id)
            if not model_name:
                continue
            key = model_name.lower()
            if key in retired_lower or key in seen:
                continue
            if (
                mh_provider == "vertex_ai"
                and not has_vertex_sdk
                and vertex_model_requires_sdk(model_name, "vertex_ai", mode)
            ):
                continue
            seen.add(key)
            added_for_cred += 1
            entry: dict[str, Any] = {
                "model_name": model_name,
                "providers": mh_provider,
                "api_key_name": api_key_name,
                "mode": mode,
                "best_for": ["general chat", "reasoning", "coding"],
                "use_case": ["chatbots", "prompt engineering", "evaluations"],
                "notes": f"Live model discovered via connected {mh_provider} provider.",
            }
            known_pricing = get_model_pricing(model_name)
            if known_pricing:
                entry["pricing"] = known_pricing
            entries.append(entry)
        provider_counts[mh_provider] = (
            provider_counts.get(mh_provider, 0) + added_for_cred
        )
        if explicit_auth and added_for_cred > 0:
            authoritative_providers.add(mh_provider)

    native_names = {
        str(getattr(native, "provider", "") or "").strip().lower()
        for native in native_rows
    }
    if rows:
        native_names |= _organization_wide_key_providers(organization_id)
    native_providers = {
        _GATEWAY_PRIMARY_DISCOVERY_PROVIDER.get(name, name) for name in native_names
    }

    for cred in rows:
        gw_name = _canonical_gateway_name(cred.provider_name)
        mh_provider = _GATEWAY_PRIMARY_DISCOVERY_PROVIDER.get(gw_name)
        if not mh_provider:
            continue
        extra_cfg = getattr(cred, "extra_config", None)
        discovered = (
            extra_cfg.get(DISCOVERED_MODELS_EXTRA_KEY)
            if isinstance(extra_cfg, dict)
            else None
        )
        explicit_auth = bool(
            getattr(cred, "models_catalog_authoritative", False)
            or (
                isinstance(extra_cfg, dict)
                and extra_cfg.get(MODELS_CATALOG_AUTHORITATIVE_KEY, False)
            )
        )
        if mh_provider in native_providers:
            # Calls use the organization's own key for this provider first, so
            # what the gateway's address lists does not describe them.
            discovered = None
            explicit_auth = False
        # The server-stored listing is the provider's catalog; the saved
        # models_list is the user's routing selection and never authoritative
        # on its own when a listing is stored.
        if isinstance(discovered, list) and discovered:
            _collect(mh_provider, discovered, explicit_auth)
            explicit_auth = False
        models_list = getattr(cred, "models_list", None)
        if isinstance(models_list, list):
            _collect(mh_provider, models_list, explicit_auth)

    for native in native_rows:
        raw_provider = str(getattr(native, "provider", "") or "").strip().lower()
        mh_provider = _GATEWAY_PRIMARY_DISCOVERY_PROVIDER.get(
            raw_provider, raw_provider
        )
        models_list, explicit_auth = _extract_models_list_from_api_key(native)
        if mh_provider and models_list:
            _collect(mh_provider, models_list, explicit_auth)

    return entries, authoritative_providers


def get_gateway_discovered_models(
    organization_id: Any,
    workspace_id: Any = None,
    *,
    exclude_providers: Any = None,
    providers: tuple[str, ...] | set[str] | list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return usable catalog dicts for models discovered on an org's connected
    AI Gateway credentials or Model Hub native keys across OpenRouter and direct
    providers (OpenAI, Anthropic, Google/Gemini, Vertex AI, xAI, DeepSeek, Mistral, etc.).

    Filters out unusable routes (batch-only, embeddings, moderation, Vertex AI
    models requiring an uninstalled SDK, and confirmed retired model IDs).
    """
    entries, _ = get_discovered_models_snapshot(
        organization_id,
        workspace_id=workspace_id,
        exclude_providers=exclude_providers,
        providers=providers,
    )
    return entries


def get_gateway_openrouter_models(
    organization_id: Any,
    workspace_id: Any = None,
) -> list[dict[str, Any]]:
    """Return catalog dicts for models discovered on an org's OpenRouter gateway key."""
    return get_gateway_discovered_models(
        organization_id,
        workspace_id=workspace_id,
        providers=("openrouter",),
    )
