"""Feature flags for MCP and connector OAuth flows.

Upstream OAuth, client OAuth, and the K2 Google Workspace pilot apps default to
enabled on self-hosted deployments and disabled on hosted deployments until
platform OAuth clients and vendor reviews are installed.
"""

from __future__ import annotations

import os

from django.conf import settings

UPSTREAM_OAUTH = "AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED"
CLIENT_OAUTH = "AGENTCC_MCP_CLIENT_OAUTH_ENABLED"
K2_APPS = "AGENTCC_MCP_K2_APPS_ENABLED"
APPROVALS = "AGENTCC_MCP_APPROVALS_ENABLED"
CATALOG = "AGENTCC_MCP_CATALOG_ENABLED"
CREDENTIAL_VAULT = "AGENTCC_MCP_CREDENTIAL_VAULT_ENABLED"

_DEFAULT_ON_SELF_HOSTED = frozenset({UPSTREAM_OAUTH, CLIENT_OAUTH, K2_APPS})
_FALSY = frozenset({"0", "false", "no", "off"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _read_raw(name: str) -> object:
    val = getattr(settings, name, None)
    if val is not None:
        return val
    return os.environ.get(name)


def _parse_bool(raw: object) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw != 0
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if not cleaned:
            return None
        if cleaned in _FALSY:
            return False
        if cleaned in _TRUTHY:
            return True
    return None


def is_hosted_deployment() -> bool:
    """Return True when running under the hosted deployment profile."""
    for key in ("AGENTCC_DEPLOYMENT_PROFILE", "DEPLOYMENT_PROFILE"):
        raw = _read_raw(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower() == "hosted"

    for key in ("FUTURE_AGI_HOSTED", "FUTUREAGI_CLOUD", "IS_HOSTED"):
        parsed = _parse_bool(_read_raw(key))
        if parsed is not None:
            return parsed

    self_hosted = _parse_bool(_read_raw("SELF_HOSTED"))
    if self_hosted is not None:
        return not self_hosted

    return False


def feature_enabled(name: str, *, default: bool | None = None) -> bool:
    """Evaluate a connector/MCP feature flag with hosted vs self-hosted defaults."""
    parsed = _parse_bool(_read_raw(name))
    if parsed is not None:
        return parsed
    if name in _DEFAULT_ON_SELF_HOSTED:
        return not is_hosted_deployment()
    return True if default is None else bool(default)


def upstream_oauth_enabled() -> bool:
    return feature_enabled(UPSTREAM_OAUTH)


def client_oauth_enabled() -> bool:
    return feature_enabled(CLIENT_OAUTH)


def k2_apps_enabled() -> bool:
    return feature_enabled(K2_APPS)


def oauth_feature_flags() -> dict[str, bool]:
    """Return the effective state of the three connector/MCP OAuth flags."""
    return {
        "upstream_oauth": upstream_oauth_enabled(),
        "client_oauth": client_oauth_enabled(),
        "k2_apps": k2_apps_enabled(),
    }


def enabled(name: str, *, default: bool | None = None) -> bool:
    """Alias for ``feature_enabled``."""
    return feature_enabled(name, default=default)
