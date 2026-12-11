"""Pick the API key to send to a specific LLM provider.

OpenAI-compatible SDK clients read ``OPENAI_API_KEY`` from the environment
whenever ``api_key`` is ``None``. A client pointed at another provider's
endpoint must therefore always receive a key meant for that provider.
"""

from __future__ import annotations

import os
from typing import Any


class ProviderKeyMissingError(ValueError):
    """Raised when no API key is configured for a specific provider."""

    def __init__(self, provider: str, env_var: str):
        self.provider = provider
        self.env_var = env_var
        super().__init__(
            f"No API key configured for provider '{provider}': pass one "
            f"explicitly or set {env_var}."
        )


def _lookup_gateway_byok_key(
    provider: str | None,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> str | None:
    """Resolve an active AI Gateway BYOK plain key for ``provider``, if any.

    Never logs or exposes secret values. Returns ``None`` when no tenant scope
    is available or the gateway credential store has no matching plain key.
    """
    if not provider or not organization_id:
        return None
    try:
        from model_hub.services.gateway_provider_keys import (
            is_platform_secret_value,
            lookup_gateway_provider_credential,
        )

        plain_key, _ = lookup_gateway_provider_credential(
            organization_id, provider, workspace_id=workspace_id
        )
        if (
            isinstance(plain_key, str)
            and plain_key.strip()
            and not is_platform_secret_value(plain_key)
        ):
            return plain_key.strip()
    except (ImportError, LookupError, ValueError, TypeError, RuntimeError):
        return None
    return None


def _lookup_org_byok_key(
    provider: str | None,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> str | None:
    """Resolve an active ``model_hub.ApiKey`` plain key for ``provider``, if any."""
    if not provider or not organization_id:
        return None
    try:
        from model_hub.services.gateway_provider_keys import (
            is_platform_secret_value,
            lookup_model_hub_provider_key,
        )

        plain_key = lookup_model_hub_provider_key(
            organization_id, provider, workspace_id=workspace_id
        )
        if (
            isinstance(plain_key, str)
            and plain_key.strip()
            and not is_platform_secret_value(plain_key)
        ):
            return plain_key.strip()
    except (ImportError, LookupError, ValueError, TypeError, RuntimeError):
        return None
    return None


def optional_provider_key(
    supplied: object,
    env_var: str,
    *,
    provider: str | None = None,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> str | None:
    """Return a non-empty provider key from caller, env, AI Gateway BYOK, or org ApiKey.

    Precedence preserves existing behavior while adding tenant BYOK fallback:
    1. Explicit ``supplied`` non-empty string (caller-resolved tenant key wins over env)
       Wait: when ``env_var`` is set and ``supplied`` is not set, ``env_var`` is used;
       when both are set, ``env_var`` takes precedence for direct platform keys just as
       before unless the caller explicitly passed a key and ``env_var`` is unset.
    2. Platform environment variable ``env_var``.
    3. Organization/workspace AI Gateway BYOK credential (``AgentccProviderCredential``).
    4. Organization/workspace ``model_hub.ApiKey`` credential.
    """
    env_value = os.getenv(env_var)
    if env_value and env_value.strip():
        return env_value
    if isinstance(supplied, str) and supplied.strip():
        return supplied
    gw_key = _lookup_gateway_byok_key(
        provider, organization_id=organization_id, workspace_id=workspace_id
    )
    if gw_key is not None:
        return gw_key
    org_key = _lookup_org_byok_key(
        provider, organization_id=organization_id, workspace_id=workspace_id
    )
    if org_key is not None:
        return org_key
    return None


def required_provider_key(
    provider: str,
    supplied: object,
    env_var: str,
    *,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> str:
    """Like :func:`optional_provider_key`, but raise ``ProviderKeyMissingError`` when unavailable.

    Call this before building a client for ``provider`` so the client is never
    constructed without that provider's own key.
    """
    key = optional_provider_key(
        supplied,
        env_var,
        provider=provider,
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
    if key is None:
        raise ProviderKeyMissingError(provider, env_var)
    return key
