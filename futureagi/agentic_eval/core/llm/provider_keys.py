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
        from django.core.exceptions import ImproperlyConfigured
        from django.db import DatabaseError

        from model_hub.services.gateway_provider_keys import (
            is_platform_secret_value,
            lookup_gateway_provider_credential,
        )
        from model_hub.utils.model_endpoints import refuse_platform_values
    except ImportError:
        return None
    try:
        plain_key, _ = lookup_gateway_provider_credential(
            organization_id, provider, workspace_id=workspace_id
        )
        if (
            isinstance(plain_key, str)
            and plain_key.strip()
            and not is_platform_secret_value(plain_key)
        ):
            refuse_platform_values(plain_key)
            return plain_key.strip()
    except (
        DatabaseError,
        ImproperlyConfigured,
        LookupError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
    ):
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
        from django.core.exceptions import ImproperlyConfigured
        from django.db import DatabaseError

        from model_hub.services.gateway_provider_keys import (
            is_platform_secret_value,
            lookup_model_hub_provider_key,
        )
        from model_hub.utils.model_endpoints import refuse_platform_values
    except ImportError:
        return None
    try:
        plain_key = lookup_model_hub_provider_key(
            organization_id, provider, workspace_id=workspace_id
        )
        if (
            isinstance(plain_key, str)
            and plain_key.strip()
            and not is_platform_secret_value(plain_key)
        ):
            refuse_platform_values(plain_key)
            return plain_key.strip()
    except (
        DatabaseError,
        ImproperlyConfigured,
        LookupError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
    ):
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
    """Return ``env_var``'s value when set, else ``supplied`` if it is a
    non-empty string, else the organization's AI Gateway BYOK or model-hub
    ``ApiKey`` credential for ``provider`` when ``organization_id`` is provided.

    The platform environment variable comes first, as it always has; a key
    supplied by the caller for this provider is the fallback; an active AI
    Gateway BYOK credential or org ``ApiKey`` for the tenant is consulted last.
    Returns ``None`` when none is set.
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
    return _lookup_org_byok_key(
        provider, organization_id=organization_id, workspace_id=workspace_id
    )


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
