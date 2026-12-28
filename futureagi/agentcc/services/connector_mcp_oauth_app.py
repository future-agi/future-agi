"""Admin configuration and SSRF-safe discovery for catalog MCP OAuth apps.

Discovery runs through connector_oauth_discovery.discover (mcp_safe_fetch
with allow_redirects=False and finite timeouts). No upstream token is minted
here. Manual client credentials are stored encrypted at rest in the organization
vault via mcp_credentials.create_oauth_client inside the same transactional
org-config write. An app that registers clients by itself stores the
registration host the admin confirmed in that write; the client is registered
before it, so that a slow vendor never holds the organization's lock.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import TypedDict

from accounts.models import Organization, User
from agentcc import mcp_features
from agentcc.models import AgentccOrgConfig
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.serializers.org_config import (
    allow_server_addition,
    connector_server_addition,
)
from agentcc.services import config_push
from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services import connector_oauth_clients as clients
from agentcc.services import connector_oauth_discovery as oauth
from agentcc.services import connector_org_app_oauth as org_app
from agentcc.services import mcp_credentials as vault
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.org_config_writer import (
    is_gateway_synced,
    write_config_version_with,
)


class OAuthAppConfiguration(TypedDict, total=False):
    """Serialized state of a catalog MCP OAuth app configuration."""

    configured: bool
    mode: str
    registration: str
    app_registration_off: bool
    has_secret: bool
    discovery_url: str
    redirect_uri: str
    version: int
    gateway_synced: bool
    mcp_enabled: bool
    mcp_turned_on: bool


class OAuthDiscoverySummary(TypedDict):
    """Serialized result of SSRF-safe OAuth discovery for a catalog app."""

    issuer: str
    dcr_supported: bool
    pkce_s256: bool
    redirect_uri: str
    registration_host: str | None


def is_catalog_oauth(entry: object) -> bool:
    """Return True when entry is a configured catalog MCP OAuth or org-app OAuth server."""
    if not isinstance(entry, Mapping):
        return False
    record = catalog.provider_record(entry)
    auth = record.get("auth") if isinstance(record, Mapping) else None
    transport = record.get("transport") if isinstance(record, Mapping) else None
    discovered = bool(
        record is not None
        and record.get("kind") == "vendor_mcp"
        and isinstance(auth, Mapping)
        and (auth.get("kind") == "mcp_oauth" or catalog.oauth2_by_discovery(record))
        and isinstance(transport, Mapping)
        and transport.get("kind") == "http"
    )
    return discovered or org_app.declared(entry) is not None


def _org_app_entry(
    plan: catalog.OAuthPlan, url: str, values: Mapping[str, str]
) -> dict[str, object]:
    entry: dict[str, object] = {
        "url": url,
        "catalog_ref": plan.catalog_ref,
        "credential": {"mode": "per_user"},
    }
    if values:
        entry["url_variables"] = dict(values)
    return entry


def configuration(org: Organization, app_id: str) -> OAuthAppConfiguration:
    """Return the current OAuth configuration status for app_id in org."""
    plan = catalog.resolve_oauth_plan(app_id)
    entry = catalog.mcp_servers(catalog.active_mcp_config(org.pk)).get(app_id)
    configured = bool(
        entry is not None
        and catalog.catalog_app_id(entry) == app_id
        and is_catalog_oauth(entry)
    )
    has_secret = (
        configured
        and AgentccMCPCredential.objects.filter(
            organization=org,
            server_id=clients.org_client_key(server_id=app_id),
            kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
            status=AgentccMCPCredential.Status.ACTIVE,
        ).exists()
    )
    own_app_only = catalog.oauth2_by_org_app(plan.provider_record)
    # The only way left where the vendor would otherwise register us by itself.
    switched_off = not own_app_only and not mcp_features.app_registration_enabled()
    manual = has_secret or own_app_only or (switched_off and not configured)
    mode = "per_user" if "user" in plan.modes else "shared"
    if configured and entry is not None:
        cred = entry.get("credential")
        if isinstance(cred, Mapping) and isinstance(cred.get("mode"), str):
            mode = str(cred["mode"])
    discovery_url = (
        str(entry["url"])
        if configured and entry is not None and isinstance(entry.get("url"), str)
        else plan.url_template
    )
    return OAuthAppConfiguration(
        configured=configured,
        mode=mode,
        registration="manual" if manual else "dcr",
        app_registration_off=switched_off,
        has_secret=has_secret,
        discovery_url=discovery_url,
        redirect_uri=connect.callback_url(),
    )


def _verify_discovery_url(data: Mapping[str, object], rendered_url: str) -> None:
    supplied = data.get("discovery_url")
    if isinstance(supplied, str) and supplied and supplied != rendered_url:
        raise catalog.ConnectorInvalid(
            "discovery_url_mismatch",
            "discovery_url does not match the catalog URL for this provider.",
            param="discovery_url",
        )


def test_discovery(app_id: str, data: Mapping[str, object]) -> OAuthDiscoverySummary:
    """Run SSRF-safe OAuth discovery against a catalog app's rendered MCP URL."""
    provider_id = data.get("provider_id")
    plan = catalog.resolve_oauth_plan(
        app_id, provider_id=provider_id if isinstance(provider_id, str) else None
    )
    raw_vars = data.get("url_variables")
    url, values = catalog.render_url(
        plan.url_template,
        plan.variables,
        raw_vars if isinstance(raw_vars, Mapping) else {},
    )
    _verify_discovery_url(data, url)
    if catalog.oauth2_by_org_app(plan.provider_record):
        declared = org_app.declared(_org_app_entry(plan, url, values))
        if declared is None:
            raise oauth.ConnectRefused(
                "sign_in_not_served", "catalogue sign-in is not served", 409
            )
        return OAuthDiscoverySummary(
            issuer=declared.issuer,
            dcr_supported=False,
            pkce_s256=True,
            redirect_uri=connect.callback_url(),
            registration_host=None,
        )
    found = connect.discover(url)
    host = connect.takes_us_by_itself(found)
    return OAuthDiscoverySummary(
        issuer=found.issuer,
        dcr_supported=host is not None,
        pkce_s256=True,
        redirect_uri=connect.callback_url(),
        registration_host=host,
    )


def _register(url: str, data: Mapping[str, object]) -> connect.Discovery:
    """What the vendor says now, once it is known to register at the host the
    admin confirmed and has registered the client that sign-ins need."""
    connect.require_app_registration()
    found = connect.discover(url)
    host = connect.takes_us_by_itself(found)
    if host is None:
        raise oauth.ConnectRefused(
            "dcr_unavailable",
            "This authorization server does not support dynamic registration. Use a manual client.",
            409,
        )
    confirmed_host = str(data.get("registration_host") or "").lower()
    if host != confirmed_host:
        raise oauth.ConnectRefused(
            "registration_host_changed",
            "The vendor's registration address changed after you confirmed. Check it again and confirm the new address.",
            409,
        )
    connect.register_shared_client(found)
    return found


def configure(
    org: Organization,
    app_id: str,
    data: Mapping[str, object],
    actor: User | None,
) -> OAuthAppConfiguration:
    """Configure an org's catalog MCP OAuth app and store any manual client secret."""
    provider_id = data.get("provider_id")
    plan = catalog.resolve_oauth_plan(
        app_id, provider_id=provider_id if isinstance(provider_id, str) else None
    )
    mode = str(data.get("mode") or "per_user")
    mode_tag = "user" if mode == "per_user" else "agent"
    if mode_tag not in plan.modes:
        raise catalog.ConnectorInvalid(
            catalog.MODE_NOT_DECLARED,
            f"Provider '{plan.provider_id}' does not support account mode '{mode}'.",
            param="mode",
        )
    raw_vars = data.get("url_variables")
    url, values = catalog.render_url(
        plan.url_template,
        plan.variables,
        raw_vars if isinstance(raw_vars, Mapping) else {},
    )
    _verify_discovery_url(data, url)
    registration = str(data.get("registration") or "manual")
    declared = (
        org_app.declared(_org_app_entry(plan, url, values))
        if catalog.oauth2_by_org_app(plan.provider_record)
        else None
    )
    if catalog.oauth2_by_org_app(plan.provider_record):
        if declared is None:
            raise oauth.ConnectRefused(
                "sign_in_not_served", "catalogue sign-in is not served", 409
            )
        if registration != "manual":
            raise oauth.ConnectRefused(
                "dcr_unavailable",
                "This provider requires a manually registered organization OAuth client.",
                409,
            )

    existing = catalog.mcp_servers(catalog.active_mcp_config(org.pk)).get(app_id)
    if existing is not None:
        raise catalog.ConnectorConflict(
            "connector_already_configured",
            f"Connector '{app_id}' is already configured. Disconnect it before changing OAuth settings.",
        )

    registered = _register(url, data) if registration == "dcr" else None

    credential_block: dict[str, object] = {"mode": mode}
    if mode == "shared":
        credential_block["kind"] = "oauth"
    server: dict[str, object] = {
        "url": url,
        "transport": plan.transport,
        "era": plan.era,
        "catalog_ref": plan.catalog_ref,
        "credential": credential_block,
    }
    if values:
        server["url_variables"] = values
    if plan.timeout_ms is not None:
        server["timeout_ms"] = plan.timeout_ms
    if plan.forward_headers:
        server["forward_headers"] = list(plan.forward_headers)

    outcome = {"turned_on": False}

    def update(config: AgentccOrgConfig) -> None:
        mcp = copy.deepcopy(config.mcp) if isinstance(config.mcp, dict) else {}
        if app_id in catalog.mcp_servers(mcp):
            raise catalog.ConnectorConflict(
                "connector_already_configured",
                f"Connector '{app_id}' is already configured.",
            )
        if mcp.get("enabled") is not True:
            mcp["enabled"] = True
            outcome["turned_on"] = True
        servers_dict = dict(catalog.mcp_servers(mcp))
        allow_server_addition(app_id, plan.catalog_ref)
        servers_dict[app_id] = server
        mcp["servers"] = servers_dict
        virtual_dict = dict(catalog.mcp_virtual_servers(mcp))
        virtual_dict[app_id] = dict(catalog.virtual_server_from_plan(plan))
        mcp["virtual_servers"] = virtual_dict
        config.mcp = mcp

    def push(config: AgentccOrgConfig) -> bool:
        if declared is not None:
            client_id = data.get("client_id")
            client_secret = data.get("client_secret")
            assert isinstance(client_id, str)
            assert isinstance(client_secret, vault.SealedSecret)
            vault.create_oauth_client(
                org,
                server_id=app_id,
                client_id=client_id,
                client_secret=client_secret,
                actor=actor,
            )
            return bool(config_push.push_org_config(str(org.pk), config))
        if registered is not None:
            connect.confirm_registration_host(org, app_id, registered, actor)
            return bool(config_push.push_org_config(str(org.pk), config))
        found = oauth.discover(url)
        if oauth.confidential_auth_method(found.auth_methods) is None:
            raise oauth.ConnectRefused(
                "manual_client_unavailable",
                "This authorization server does not accept a confidential client.",
                409,
            )
        client_id = data.get("client_id")
        client_secret = data.get("client_secret")
        assert isinstance(client_id, str)
        assert isinstance(client_secret, vault.SealedSecret)
        vault.create_oauth_client(
            org,
            server_id=app_id,
            client_id=client_id,
            client_secret=client_secret,
            actor=actor,
        )
        return bool(config_push.push_org_config(str(org.pk), config))

    with connector_server_addition():
        config, warnings = write_config_version_with(
            org,
            update,
            user=actor,
            description=f"Configure MCP OAuth app {app_id}",
            push=push,
        )
    result = configuration(org, app_id)
    result["version"] = config.version
    result["gateway_synced"] = is_gateway_synced(warnings)
    result["mcp_enabled"] = (
        isinstance(config.mcp, dict) and config.mcp.get("enabled") is True
    )
    result["mcp_turned_on"] = outcome["turned_on"]
    return result
