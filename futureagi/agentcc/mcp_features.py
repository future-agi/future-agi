"""Independent deployment gates, never organization-writable configuration.

Upstream OAuth, client OAuth and K2 apps default on only when self-hosted;
other missing/invalid settings fail closed. The catalogue switch is the
exception where servers are shown or hidden: there it is on unless turned off.
The Call log, its export and the client setup text are on unless turned off too.
"""

from __future__ import annotations

import os

from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import JsonResponse

from agentcc.services.siem_settings import export_enabled
from tfc.ee_loader import is_cloud_env
from tfc.utils.api_errors import build_error_envelope

UPSTREAM_OAUTH = "AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED"
CLIENT_OAUTH = "AGENTCC_MCP_CLIENT_OAUTH_ENABLED"
K2_APPS = "AGENTCC_MCP_K2_APPS_ENABLED"
APP_REGISTRATION = "AGENTCC_MCP_APP_REGISTRATION_ENABLED"
APPROVALS = "AGENTCC_MCP_APPROVALS_ENABLED"
CLIENT_INSTALLS = "AGENTCC_MCP_CLIENT_INSTALLS_ENABLED"
TOOL_CALL_EXPLORER = "AGENTCC_MCP_TOOL_CALL_EXPLORER_ENABLED"
TOOL_CALL_DOWNLOAD = "AGENTCC_MCP_TOOL_CALL_DOWNLOAD_ENABLED"
CATALOG = "AGENTCC_MCP_CATALOG_ENABLED"
CREDENTIAL_VAULT = "AGENTCC_MCP_CREDENTIAL_VAULT_ENABLED"
VIRTUAL_SERVERS = "AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED"
DCR_ONE_CLICK = "AGENTCC_MCP_DCR_ONE_CLICK_ENABLED"
QUICK_CONNECT = "AGENTCC_MCP_QUICK_CONNECT_ENABLED"

_DEFAULT_ON_SELF_HOSTED = frozenset({UPSTREAM_OAUTH, CLIENT_OAUTH, K2_APPS})
# Off on Cloud and self-hosted until that way's security review is signed. Then
# this line turns it on.
_APP_REGISTRATION_DEFAULT = False
_FALSY = frozenset({"0", "false", "no", "off"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
K2_GROUPS = frozenset({"google", "microsoft", "arcade"})
K2_IDS = frozenset(
    {
        "gmail",
        "google-calendar",
        "google-bigquery",
        "microsoft-outlook",
        "microsoft-teams",
        "arcade",
    }
)
OAUTH_KINDS = frozenset({"oauth", "oauth2", "mcp_oauth"})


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

    return is_cloud_env(getattr(settings, "CLOUD_DEPLOYMENT", ""))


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


def app_registration_enabled() -> bool:
    """Whether an admin can set up a catalogue app whose vendor gets to know
    Future AGI by itself (as a client it registers, or by our client metadata
    document), and people can sign in to one set up that way. An app with the
    organization's own OAuth app does not need it."""
    return enabled(UPSTREAM_OAUTH) and feature_enabled(
        APP_REGISTRATION, default=_APP_REGISTRATION_DEFAULT
    )


def client_oauth_enabled() -> bool:
    return feature_enabled(CLIENT_OAUTH)


def k2_apps_enabled() -> bool:
    return feature_enabled(K2_APPS)


def tool_call_explorer_enabled() -> bool:
    """Whether the Call log's page and API are on: on unless switched off."""
    return tool_calls_enabled()


def tool_call_download_enabled() -> bool:
    """Whether the Call log can be exported as a file."""
    return tool_call_downloads_enabled()


def dcr_one_click_enabled() -> bool:
    """Whether 1-click DCR/CIMD catalog sign-in is enabled.

    Requires upstream OAuth. An explicit ``AGENTCC_MCP_DCR_ONE_CLICK_ENABLED``
    override wins; otherwise follows ``app_registration_enabled()``.
    """
    if not enabled(UPSTREAM_OAUTH):
        return False
    explicit = _parse_bool(_read_raw(DCR_ONE_CLICK))
    if explicit is not None:
        return explicit
    return app_registration_enabled()


def quick_connect_enabled() -> bool:
    """Whether the 1-click quick-connect endpoint is enabled (on unless off)."""
    return feature_enabled(QUICK_CONNECT, default=True)


def oauth_feature_flags() -> dict[str, bool]:
    """Return the effective state of the three connector/MCP OAuth flags."""
    return {
        "upstream_oauth": upstream_oauth_enabled(),
        "client_oauth": client_oauth_enabled(),
        "k2_apps": k2_apps_enabled(),
    }


def one_click_readiness() -> dict[str, bool]:
    """Return effective readiness flags for 1-click OAuth, DCR, K2, and quick-connect."""
    return {
        "upstream_oauth": enabled(UPSTREAM_OAUTH),
        "client_oauth": enabled(CLIENT_OAUTH),
        "k2_apps": enabled(K2_APPS),
        "app_registration": app_registration_enabled(),
        "dcr_one_click": dcr_one_click_enabled(),
        "quick_connect": quick_connect_enabled(),
    }


def enabled(name: str) -> bool:
    """Return whether deployment feature gate ``name`` is enabled."""
    if name in _DEFAULT_ON_SELF_HOSTED:
        value = os.environ.get(name)
        if value is None:
            # Any sign of a hosted deployment keeps it off, as feature_enabled reads it.
            return not (
                is_cloud_env(getattr(settings, "CLOUD_DEPLOYMENT", ""))
                or is_hosted_deployment()
            )
        return value.strip().lower() in {"true", "1", "yes", "on"}
    return getattr(settings, name, False) is True


def tool_calls_enabled() -> bool:
    """Whether the tool-call log is on: what its API and the MCP status check."""
    return bool(
        getattr(settings, "AGENTCC_MCP_TOOL_CALLS_ENABLED", True)
    ) and feature_enabled(TOOL_CALL_EXPLORER, default=True)


def tool_call_downloads_enabled() -> bool:
    """Whether the tool-call log can be downloaded."""
    return (
        tool_calls_enabled()
        and bool(getattr(settings, "AGENTCC_MCP_TOOL_CALL_DOWNLOADS_ENABLED", True))
        and feature_enabled(TOOL_CALL_DOWNLOAD, default=True)
    )


def capabilities() -> dict[str, bool]:
    """Every MCP switch the console waits for, each read where the server
    itself checks it, so the console offers what a request would be given."""
    from agentcc.mcp_release_gates import disabled

    return {
        "catalog": disabled(CATALOG) is None,
        "credential_vault": disabled(CREDENTIAL_VAULT) is None,
        "virtual_servers": disabled(VIRTUAL_SERVERS) is None,
        "upstream_oauth": enabled(UPSTREAM_OAUTH),
        "connector_oauth_callback_v2": True,
        "client_oauth": client_oauth_enabled(),
        "k2_apps": enabled(K2_APPS),
        # Setup text for a client, made in the browser: it needs no service.
        "client_installs": feature_enabled(CLIENT_INSTALLS, default=True),
        "tool_call_explorer": tool_call_explorer_enabled(),
        "tool_call_download": tool_call_download_enabled(),
        "siem_export": export_enabled(),
        "approvals": feature_enabled(APPROVALS, default=True),
    }


def k2_app(app_id: str, card: object = None) -> bool:
    """Return whether ``app_id`` is a K2 pilot app."""
    return app_id in K2_IDS


def app_visible(app_id: str, card: object = None) -> bool:
    """Return whether catalog app ``app_id`` is visible on this deployment."""
    return enabled(K2_APPS) or not k2_app(app_id, card)


def server_visible(entry: object) -> bool:
    """Return whether an org MCP server entry is visible under deployment gates."""
    if not isinstance(entry, dict):
        return True
    credential = entry.get("credential")
    credential = credential if isinstance(credential, dict) else {}
    if not enabled(UPSTREAM_OAUTH) and (
        credential.get("mode") == "per_user" or credential.get("kind") in OAUTH_KINDS
    ):
        return False
    ref = entry.get("catalog_ref") or entry.get("catalogRef") or ""
    ref = ref if isinstance(ref, str) else ""
    # On unless switched off, as the catalogue's own pages read it: apps added
    # there must stay listed and possible to disconnect.
    if ref and not feature_enabled(CATALOG):
        return False
    app_id = ref.split("/", 1)[0]
    return app_visible(app_id)


def hidden_server(org_id: object, server_id: str) -> bool:
    """Return True when ``server_id`` exists in ``org_id`` but is feature-gated off."""
    if feature_enabled(CATALOG) and enabled(UPSTREAM_OAUTH) and enabled(K2_APPS):
        return False
    from agentcc.services.mcp_upstream_oauth import server_entry

    try:
        entry = server_entry(org_id, server_id, include_hidden=True)
    except (ValueError, ValidationError):
        return False
    return entry is not None and not server_visible(entry)


def not_found() -> JsonResponse:
    """Return a standard 404 error envelope with no-store caching."""
    response = JsonResponse(
        build_error_envelope("Not found.", status_code=404, code="not_found"),
        status=404,
    )
    response["Cache-Control"] = "no-store"
    return response
