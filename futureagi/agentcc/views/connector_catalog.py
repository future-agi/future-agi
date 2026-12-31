"""Read-only connector catalog API under ``/agentcc/connectors/catalog/``.

Serves the organization's browsable connector catalog with dead-host filtering,
OAuth-first provider ranking, search, and pagination backed by
``agentcc.services.connector_catalog_filter`` and the org's connected MCP
server state.
"""

from __future__ import annotations

import gzip
import json
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from rest_framework import serializers
from rest_framework import status as drf_status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession
from agentcc import mcp_features
from agentcc.contracts.gateway_admin import MCPServerOrgConfig
from agentcc.mcp_personal_auth import (
    IsIndividualPrincipal,
    PersonalConnectionAuthentication,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.permissions import (
    IsOrgGatewayAdmin,
    RefusesSupportWritesMixin,
    may_change_gateway,
)
from agentcc.serializers.connector_managed_page import (
    ConnectorManagedPageResponseSerializer,
)
from agentcc.serializers.connector_quick_connect import (
    ConnectorQuickConnectRequestSerializer,
    ConnectorQuickConnectResponseSerializer,
)
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services import connector_catalog as _catalog_service
from agentcc.services import connector_managed_page as managed_page_service
from agentcc.services import connector_quick_connect as quick_connect_service
from agentcc.services import connector_tool_router as _tool_router
from agentcc.services import connector_virtual_bundles as virtual_bundles
from agentcc.services import managed_connector_catalog as managed_catalog
from agentcc.services import managed_tool_pricing
from agentcc.services.config_push import OrgConfigRejected
from agentcc.services.connector_catalog_filter import (
    enrich_app_one_click,
    filter_app_providers,
    is_sunset_app,
    resolve_app_alias,
    search_and_paginate_catalog,
)
from agentcc.services.connector_catalog_parts import bundle_path
from agentcc.services.connector_oauth_readiness import (
    installed_client_groups_fingerprint,
    load_platform_clients,
)
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from agentcc.services.mcp_server_health import reported_health
from agentcc.services.org_config_writer import GATEWAY_SYNC_FAILED_MESSAGE
from agentcc.services.routing_key_rules import with_rejection_param
from agentcc.views.mcp_probe import MCPProbeOrgThrottle
from integrations.services.credentials import EncryptionKeyNotConfigured
from model_hub.utils.credential_encryption import log_credential_write_refused
from tfc.constants.levels import Level
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

_DEFAULT_BUNDLE_PATH = (
    Path(__file__).resolve().parents[1] / "connector_catalog" / "catalog.json"
)
_DEFAULT_GZ_BUNDLE_PATH = (
    Path(__file__).resolve().parents[1] / "connector_catalog" / "catalog.json.gz"
)
_GATEWAY_FALLBACK_BUNDLE_PATH = (
    Path(__file__).resolve().parents[3]
    / "agentcc-gateway"
    / "catalog"
    / "connectors"
    / "dist"
    / "catalog.json.gz"
)
_CACHE_LOCK = threading.Lock()
_CACHED_KEY: (
    tuple[
        str,
        int,
        int,
        bool | None,
        tuple[str, ...],
        bool,
        bool,
        bool,
        bool,
        bool,
        tuple[str, ...],
    ]
    | None
) = None
_CACHED_BUNDLE: dict[str, Any] | None = None

_ERRORS = dict.fromkeys((400, 401, 403, 404), AgentccErrorResponseSerializer)
_BUNDLE_ERRORS = dict.fromkeys(
    (400, 401, 403, 404, 409), AgentccErrorResponseSerializer
)


def _rest_runtime_configured() -> bool | None:
    """Return whether the REST connectors runtime is known configured/absent.

    ``AGENTCC_CONNECTORS_RUNTIME_URL`` belongs to the Go connectors service and
    deployments need not pass it to Django, so an unset URL fails open
    (``None``). Setting ``AGENTCC_REST_RUNTIME_CONFIGURED`` explicitly to a
    falsy value (for example ``false``) signals that the runtime is absent so
    REST-only connectors report ``rest_runtime_not_configured``.
    """
    if (os.environ.get("AGENTCC_CONNECTORS_RUNTIME_URL") or "").strip():
        return True
    explicit = (os.environ.get("AGENTCC_REST_RUNTIME_CONFIGURED") or "").strip().lower()
    if explicit in {"0", "false", "no", "off"}:
        return False
    if explicit in {"1", "true", "yes", "on"}:
        return True
    return None


def _bundle_path() -> Path:
    override = (os.environ.get("AGENTCC_CONNECTOR_CATALOG_PATH") or "").strip()
    if override:
        return Path(override)
    if _DEFAULT_BUNDLE_PATH.exists():
        return _DEFAULT_BUNDLE_PATH
    if _DEFAULT_GZ_BUNDLE_PATH.exists():
        return _DEFAULT_GZ_BUNDLE_PATH
    if _GATEWAY_FALLBACK_BUNDLE_PATH.exists():
        return _GATEWAY_FALLBACK_BUNDLE_PATH
    return _DEFAULT_BUNDLE_PATH


def _read_bundle_json(path: Path) -> dict[str, Any]:
    raw_bytes = path.read_bytes()
    if path.suffix == ".gz":
        raw_bytes = gzip.decompress(raw_bytes)
    data: dict[str, Any] = json.loads(raw_bytes.decode("utf-8"))
    return data


def _managed_vendor_env_fingerprint() -> tuple[str, ...]:
    """Return a cache key fragment capturing managed-vendor env configuration."""
    parts: list[str] = [
        f"enabled={os.environ.get('AGENTCC_MANAGED_VENDOR_ENABLED', '').strip()}",
        f"bridge={os.environ.get('AGENTCC_MANAGED_VENDOR_BRIDGE_STANDARD_KEYS', '').strip()}",
        f"django_base={os.environ.get('AGENTCC_MCP_DJANGO_BASE_URL', '').strip()}",
        f"django_secret={bool(os.environ.get('AGENTCC_MCP_DJANGO_SECRET', '').strip())}",
    ]
    present: set[str] = set()
    for k, v in os.environ.items():
        if not v or not v.strip():
            continue
        if k.startswith("MANAGED_VENDOR_KEY_"):
            present.add(k)
    for env_names in managed_catalog.STANDARD_VENDOR_KEY_ENV_MAP.values():
        for env_name in env_names:
            val = os.environ.get(env_name)
            if val and val.strip():
                present.add(env_name)
    parts.extend(sorted(present))
    return tuple(parts)


def clear_catalog_cache() -> None:
    """Clear the in-process catalog bundle cache safely."""
    global _CACHED_BUNDLE, _CACHED_KEY  # noqa: PLW0603 - module cache vars monkeypatched directly by tests
    with _CACHE_LOCK:
        _CACHED_KEY = None
        _CACHED_BUNDLE = None


_SIGN_IN_OFFER_KEYS = (
    "connect",
    "one_click_ready",
    "account_modes",
    "url_template",
    "url_variables",
    "catalog_ref",
)


def _add_catalog_available() -> bool:
    """Return whether the add-plan connector catalog bundle is currently readable."""
    from agentcc.services import connector_catalog as _catalog_service

    try:
        _catalog_service.load_bundle()
    except _catalog_service.ConnectorCatalogError:
        return False
    return True


def _strip_sign_in_offers(app: Mapping[str, Any]) -> dict[str, Any]:
    """Strip sign-in connect metadata from non-managed providers when the
    add-plan catalog is unavailable, without mutating cached bundle dicts."""
    out = dict(app)
    providers = out.get("providers")
    if isinstance(providers, list):
        cleaned: list[Any] = []
        for p in providers:
            if isinstance(
                p, Mapping
            ) and not managed_catalog.is_managed_vendor_provider(p):
                p_copy = {k: v for k, v in p.items() if k not in _SIGN_IN_OFFER_KEYS}
                cleaned.append(p_copy)
            else:
                cleaned.append(p)
        out["providers"] = cleaned
    return out


def _overlay_managed_pricing(
    app: Mapping[str, Any],
    summaries: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    """Overlay live DB-aware ``managed_pricing`` onto a shallow copy of ``app``
    without mutating cached bundle dicts."""
    app_id = str(app.get("id") or "")
    summary = summaries.get(app_id)
    if summary is None:
        return dict(app)
    providers = app.get("providers")
    if not isinstance(providers, list):
        return dict(app)
    has_managed = any(
        isinstance(p, Mapping) and managed_catalog.is_managed_vendor_provider(p)
        for p in providers
    )
    if not has_managed:
        return dict(app)
    out = dict(app)
    new_providers: list[Any] = []
    any_ready = False
    for p in providers:
        if isinstance(p, Mapping) and managed_catalog.is_managed_vendor_provider(p):
            p_copy = dict(p)
            p_copy["managed_pricing"] = dict(summary)
            if p_copy.get("managed_ready") is True:
                any_ready = True
            new_providers.append(p_copy)
        else:
            new_providers.append(p)
    out["providers"] = new_providers
    if any_ready:
        out["managed_pricing"] = dict(summary)
    return out


def _load_catalog_bundle() -> dict[str, Any]:
    """Load and cache the connector catalog JSON bundle if present on disk.

    The lock intentionally covers the complete cold rebuild.  Catalog loading is
    a single-flight operation: callers arriving during a rebuild wait, then
    re-check the cache key and reuse the one bundle produced by the winner.
    """
    global _CACHED_BUNDLE, _CACHED_KEY  # noqa: PLW0603 - module cache vars monkeypatched directly by tests

    with _CACHE_LOCK:
        path = bundle_path()
        try:
            stat = path.stat()
        except OSError:
            return {
                "version": "",
                "sha256": "",
                "source_commit": "",
                "apps": [],
            }

        runtime_configured = _rest_runtime_configured()
        # Resolve the platform client registry once and thread this immutable
        # snapshot through every per-provider readiness check below.
        clients = load_platform_clients()
        clients_fp = installed_client_groups_fingerprint(clients=clients)
        managed_fp = _managed_vendor_env_fingerprint()
        key = (
            str(path),
            stat.st_mtime_ns,
            stat.st_size,
            runtime_configured,
            clients_fp,
            mcp_features.upstream_oauth_enabled(),
            mcp_features.app_registration_enabled(),
            mcp_features.dcr_one_click_enabled(),
            mcp_features.k2_apps_enabled(),
            microsoft_connect_gate.connect_enabled(),
            managed_fp,
        )
        if _CACHED_KEY == key and _CACHED_BUNDLE is not None:
            return _CACHED_BUNDLE

        try:
            raw = _catalog_service.read_bundle_json(path)
        except (OSError, ValueError, TypeError):
            return {
                "version": "",
                "sha256": "",
                "source_commit": "",
                "apps": [],
            }

        providers_by_app: dict[str, list[dict[str, Any]]] = {}
        for provider in raw.get("providers") or []:
            if not isinstance(provider, dict):
                continue
            app_id = provider.get("app")
            if isinstance(app_id, str) and app_id:
                providers_by_app.setdefault(app_id, []).append(provider)

        apps: list[dict[str, Any]] = []
        for app in raw.get("apps") or []:
            if not isinstance(app, dict):
                continue
            app_id = app.get("id")
            if not isinstance(app_id, str) or not app_id:
                continue
            providers = list(app.get("providers") or providers_by_app.get(app_id, []))
            entry = filter_app_providers(
                {
                    **app,
                    "id": app_id,
                    "providers": providers,
                },
                rest_runtime_configured=runtime_configured,
                clients=clients,
            )
            apps.append(entry)

        enriched_apps = [
            enrich_app_one_click(
                _apply_effective_managed_readiness(
                    entry,
                    rest_runtime_configured=runtime_configured,
                    clients=clients,
                ),
                rest_runtime_configured=runtime_configured,
                clients=clients,
            )
            for entry in apps
        ]
        enriched_by_id = {
            entry["id"]: entry for entry in enriched_apps if entry.get("id")
        }
        bundle = {
            "version": str(raw.get("version") or ""),
            "sha256": str(raw.get("sha256") or ""),
            "source_commit": str(
                raw.get("sourceCommit") or raw.get("source_commit") or ""
            ),
            "apps": apps,
            "enriched_apps": enriched_apps,
            "enriched_by_id": enriched_by_id,
        }
        _CACHED_KEY = key
        _CACHED_BUNDLE = bundle
        return bundle


def _parse_catalog_ref(catalog_ref: Any) -> tuple[str, str]:
    """Extract (app_id, provider_id) from a string or dict catalog_ref."""
    if isinstance(catalog_ref, dict):
        app_ref = str(catalog_ref.get("app") or catalog_ref.get("app_id") or "").strip()
        prov_ref = str(
            catalog_ref.get("provider") or catalog_ref.get("provider_id") or ""
        ).strip()
        return app_ref, prov_ref
    if isinstance(catalog_ref, str):
        raw = catalog_ref.strip()
        if "/" in raw:
            app_part, rest = raw.split("/", 1)
            prov_part = rest.split("@", 1)[0].strip()
            return app_part.strip(), prov_part
        if raw:
            return raw, ""
    return "", ""


def _live_mcp_server_status(organization) -> dict[str, dict[str, Any]]:
    """Fetch live per-server MCP reachability and tool counts from the gateway."""
    org_id = getattr(organization, "id", None)
    if not org_id:
        return {}
    try:
        payload = get_gateway_client().mcp_status(org_id=str(org_id))
    except (GatewayClientError, Exception):  # noqa: BLE001 - catalog degrades cleanly when gateway unreachable
        return {}
    if not isinstance(payload, dict):
        return {}
    servers = payload.get("servers")
    if not isinstance(servers, list):
        return {}
    by_id: dict[str, dict[str, Any]] = {}
    for row in servers:
        if not isinstance(row, dict):
            continue
        sid = row.get("server_id") or row.get("id")
        if isinstance(sid, str) and sid:
            by_id[sid] = row
    return by_id


def _server_trusts_annotations(cfg: dict[str, Any]) -> bool:
    """Return whether the gateway trusts this server's tool annotations.

    The value is read the way the config push sends it to the gateway (the
    first spelling present, validated by the server contract). Unset, false
    or a value the contract refuses means not trusted, as on the gateway.
    """
    raw = {
        key: cfg[key]
        for key in ("trusted_annotations", "trustedAnnotations")
        if key in cfg
    }
    if not raw:
        return False
    try:
        parsed = MCPServerOrgConfig.model_validate(raw)
    except ValueError:  # pydantic's ValidationError is a ValueError
        return False
    return parsed.trusted_annotations is True


def _sign_in_servers(
    organization, user, configured: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """What the page needs of the organization's servers that people sign in to,
    by server id: how the account is held, whether this person has one, where
    they start, and the host it is for, from the ``configured`` servers. A stored
    key needs none of it."""
    if user is None or not mcp_features.enabled(mcp_features.UPSTREAM_OAUTH):
        return {}
    from agentcc.services import connector_catalog as _catalog_service
    from agentcc.services.mcp_upstream_oauth import host_of

    hosts = {
        server_id: host_of(entry.get("url"))
        for server_id, entry in configured.items()
        if isinstance(entry, dict)
    }
    result: dict[str, dict[str, Any]] = {}
    for servers in _catalog_service._org_connectors(organization, user).values():
        for server in servers:
            mode = server["credential_mode"]
            shared = bool(server.get("shared_oauth"))
            if mode != "per_user" and not shared:
                continue
            result[server["server_id"]] = {
                "server_host": hosts.get(server["server_id"]),
                "credential_mode": mode,
                "connected": server["connected"],
                "start_url": server.get("start_url"),
                **({"start": server["start"]} if "start" in server else {}),
                **({"accounts": server["accounts"]} if shared else {}),
            }
    return result


def _credential_mode(cfg: dict[str, Any]) -> str:
    """How a saved server signs in: its credential's mode, ``shared`` for a key
    saved in the entry itself, else ``none``."""
    credential = cfg.get("credential")
    mode = cfg.get("credential_mode") or (
        credential.get("mode") if isinstance(credential, dict) else None
    )
    if mode:
        return str(mode).strip()
    auth = cfg.get("auth")
    has_key = isinstance(auth, dict) and bool(auth.get("token") or auth.get("key"))
    return "shared" if has_key else "none"


def _org_catalog_servers_by_app(
    organization,
    apps_by_id: dict[str, dict[str, Any]] | None = None,
    user=None,
) -> dict[str, list[dict[str, Any]]]:
    """Return per-app configured MCP server cards enriched with live discovery status.

    ``user`` is the person who reads: a server that people sign in to is
    connected when they have an account on it, not when it is configured.

    With ``apps_by_id``, a server saved under a retired app id (a sunset twin
    such as ``grafana-mcp``) is also listed under the app that replaced it
    (``grafana``), so the product's card shows the connection.
    """
    try:
        config_row = (
            # The org's one config: the caller's workspace must not hide it.
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=organization, is_active=True, deleted=False
            )
            .order_by("-version")
            .first()
        )
    except Exception:  # noqa: BLE001 - best-effort org config lookup; catalog falls back to unconnected
        return {}
    if config_row is None or not isinstance(config_row.mcp, dict):
        return {}
    servers = config_row.mcp.get("servers")
    if not isinstance(servers, dict) or not servers:
        return {}

    live_by_id = _live_mcp_server_status(organization)
    sign_in = _sign_in_servers(organization, user, servers)
    by_app: dict[str, list[dict[str, Any]]] = {}
    for server_key, server_cfg in servers.items():
        if not isinstance(server_key, str) or not server_key:
            continue
        cfg = server_cfg if isinstance(server_cfg, dict) else {}
        enabled = cfg.get("enabled", True) is not False
        catalog_ref = cfg.get("catalog_ref")
        app_ref, prov_ref = _parse_catalog_ref(catalog_ref)
        target_app = app_ref or server_key

        live = live_by_id.get(server_key)
        healthy: bool | None = None
        reachable: bool | None = None
        tool_count = 0
        discovered = False
        last_discovered_at: str | None = None
        status = "disabled" if not enabled else "configured"

        if isinstance(live, dict):
            raw_tools = live.get("tool_count")
            if isinstance(raw_tools, int) and raw_tools >= 0:
                tool_count = raw_tools
            refreshed_at = live.get("last_refreshed_at")
            healthy = reported_health(live, cfg)
            if healthy is True:
                reachable = True
                discovered = tool_count > 0 or bool(refreshed_at)
                if discovered and isinstance(refreshed_at, str) and refreshed_at:
                    last_discovered_at = refreshed_at
                status = "healthy" if enabled else "disabled"
            elif healthy is False:
                # A server that the gateway cannot judge yet stays "configured"
                # and counts as connected.
                reachable = False
                discovered = False
                status = "unreachable" if enabled else "disabled"

        card = {
            "server_id": server_key,
            "catalog_ref": catalog_ref,
            "provider": prov_ref or str(cfg.get("provider") or ""),
            "credential_mode": _credential_mode(cfg),
            # The approval preview needs this: the gateway trusts a tool's
            # readOnlyHint only on a server marked trusted_annotations.
            "trusted_annotations": _server_trusts_annotations(cfg),
            "enabled": enabled,
            "connected": bool(enabled and reachable is not False),
            "reachable": reachable,
            "healthy": healthy,
            "discovered": discovered,
            "tool_count": tool_count,
            "status": status,
            "last_discovered_at": last_discovered_at,
            **sign_in.get(server_key, {}),
        }
        keys = [target_app]
        if server_key != target_app:
            keys.append(server_key)
        if apps_by_id:
            for key in list(keys):
                resolved, chain = resolve_app_alias(key, apps_by_id)
                resolved_id = str((resolved or {}).get("id") or "")
                if chain and resolved_id and resolved_id not in keys:
                    keys.append(resolved_id)
        for key in keys:
            by_app.setdefault(key, []).append(card)
    return by_app


def _connected_app_ids(
    organization,
    apps_by_id: dict[str, dict[str, Any]] | None = None,
    servers_by_app: dict[str, list[dict[str, Any]]] | None = None,
) -> set[str]:
    """Return app IDs with an enabled, reachable server in active MCP config.

    A server the gateway reports unreachable does not count; one it has not
    reported on yet still does. Pass ``servers_by_app`` to reuse the cards a
    view already built (one gateway status call per request).
    """
    by_app = (
        servers_by_app
        if servers_by_app is not None
        else _org_catalog_servers_by_app(organization, apps_by_id)
    )
    connected: set[str] = set()
    for app_id, server_cards in by_app.items():
        if any(
            s.get("enabled")
            and s.get("reachable") is not False
            and s.get("connected") is not False
            for s in server_cards
        ):
            connected.add(app_id)
    return connected


def _server_cards(
    organization, user, apps_by_id: dict[str, dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """Per app, its servers: what the gateway reports of each, and what is
    saved for it. A server whose key the push does not send is not connected,
    whatever the gateway last reported."""
    by_app = _org_catalog_servers_by_app(organization, apps_by_id, user)
    if not by_app:
        return by_app
    saved = _catalog_service.saved_servers(organization, user)
    return {
        app_id: [
            {
                **card,
                **saved[card["server_id"]],
                "connected": bool(
                    saved[card["server_id"]]["connected"]
                    and card["reachable"] is not False
                    and card["enabled"]
                ),
            }
            if card["server_id"] in saved
            else card
            for card in cards
        ]
        for app_id, cards in by_app.items()
    }


def _with_connect_facts(organization, apps: list[dict[str, Any]]) -> list[dict]:
    """``apps`` with how the org connects each: its providers' ``credential``,
    URL variables, account modes and tools.

    A catalogue record declares a key (``auth``); only the service's plan says
    what this deployment can take and store. A provider without a plan gets no
    ``credential``, so the console does not offer it."""
    slots = managed_catalog.active_managed_vault_slots()
    shown = []
    for app in apps:
        try:
            card = _catalog_service.connect_card(
                organization,
                app["id"],
                app.get("servers") or [],
                active_vault_slots=slots,
            )
        except _catalog_service.CatalogUnavailable:
            return apps
        shown.append(app if card is None else _merged_card(app, card))
    return shown


def _merged_card(app: dict[str, Any], card: dict[str, Any]) -> dict[str, Any]:
    planned = {provider["id"]: provider for provider in card["providers"]}
    held = "coming_soon" in (app.get("status"), card.get("status"))
    default = app.get("default_provider")
    return {
        **app,
        **card,
        "providers": [
            {**provider, **planned.get(provider.get("id"), {})}
            for provider in app.get("providers") or []
        ],
        "default_provider": None
        if held
        else default
        if default in planned
        else card["default_provider"],
    }


class ConnectorCatalogQuerySerializer(serializers.Serializer):
    category = serializers.RegexField(r"^[a-z][a-z0-9-]{0,31}$", required=False)
    q = serializers.CharField(max_length=100, required=False)
    kind = serializers.CharField(max_length=64, required=False)
    tier = serializers.CharField(max_length=32, required=False)
    auth_mode = serializers.ChoiceField(
        choices=["oauth", "api_key", "managed", "no_auth"], required=False
    )
    auth = serializers.ChoiceField(
        choices=["oauth", "instant", "no_auth", "api_key", "managed"], required=False
    )
    one_click = serializers.ChoiceField(choices=["true", "false"], required=False)
    instant = serializers.ChoiceField(choices=["true", "false"], required=False)
    intent = serializers.RegexField(r"^[a-z][a-z0-9_-]{0,47}$", required=False)
    has_triggers = serializers.ChoiceField(choices=["true", "false"], required=False)
    sort = serializers.ChoiceField(
        choices=["popular", "recommended", "most_tools", "alpha", "a_z"],
        required=False,
        default="popular",
    )
    connected = serializers.ChoiceField(choices=["true", "false"], required=False)
    page = serializers.IntegerField(min_value=1, required=False, default=1)
    limit = serializers.IntegerField(
        min_value=1, max_value=200, required=False, default=50
    )


class ConnectorCatalogMetaSerializer(serializers.Serializer):
    version = serializers.CharField(allow_blank=True)
    sha256 = serializers.CharField(allow_blank=True)
    source_commit = serializers.CharField(allow_blank=True)


class ConnectorCatalogListResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    results = serializers.ListField(child=serializers.DictField())
    catalog = ConnectorCatalogMetaSerializer()


class ConnectorCatalogAppResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = serializers.DictField()


class _ConnectorCatalogBaseView(APIView):
    permission_classes = [IsAuthenticated]
    gm = GeneralMethods()

    def _require_org_member(self, request):
        org = getattr(request, "organization", None)
        if org is None:
            return None, self.gm.bad_request("Organization context is required")
        level = request.user.get_membership_level(org)
        if level is None or level < Level.VIEWER:
            raise PermissionDenied("Organization membership is required.")
        workspace = getattr(request, "workspace", None)
        if (
            workspace is not None
            and getattr(workspace, "organization_id", None) != org.id
        ):
            raise PermissionDenied("Workspace does not belong to this organization.")
        return org, None


class ConnectorCatalogListView(_ConnectorCatalogBaseView):
    @validated_request(
        query_serializer=ConnectorCatalogQuerySerializer,
        responses={200: ConnectorCatalogListResponseSerializer, **_ERRORS},
        reject_unknown_fields=True,
    )
    def get(self, request):
        org, err = self._require_org_member(request)
        if err is not None:
            return err

        bundle = _load_catalog_bundle()
        has_pre_enriched = isinstance(bundle.get("enriched_apps"), list)
        source_apps = bundle["enriched_apps"] if has_pre_enriched else bundle["apps"]
        apps_by_id = (
            bundle["enriched_by_id"]
            if isinstance(bundle.get("enriched_by_id"), dict)
            else {app["id"]: app for app in source_apps}
        )
        servers_by_app = _server_cards(org, request.user, apps_by_id)
        connected_ids = _connected_app_ids(org, apps_by_id, servers_by_app)
        apps = [
            {
                **(
                    app if has_pre_enriched else _apply_effective_managed_readiness(app)
                ),
                "connected": app["id"] in connected_ids,
                **(
                    {"servers": servers_by_app[app["id"]]}
                    if app["id"] in servers_by_app
                    else {}
                ),
            }
            for app in source_apps
        ]

        query = request.validated_query_data
        kind_filter = query.get("kind")
        if kind_filter:
            apps = [
                app
                for app in apps
                if any(
                    isinstance(p, dict) and p.get("kind") == kind_filter
                    for p in (app.get("providers") or [])
                )
            ]

        tier_filter = (query.get("tier") or "").strip().lower()
        if tier_filter:
            apps = [
                app
                for app in apps
                if str(app.get("tier") or "").strip().lower() == tier_filter
                or any(
                    isinstance(p, dict)
                    and str(p.get("tier") or (p.get("quality") or {}).get("tier") or "")
                    .strip()
                    .lower()
                    == tier_filter
                    for p in (app.get("providers") or [])
                )
            ]

        connected_param = query.get("connected")
        if connected_param is not None:
            want_connected = connected_param == "true"
            apps = [app for app in apps if bool(app.get("connected")) is want_connected]

        page_num = int(query.get("page") or 1)
        limit = int(query.get("limit") or 50)

        one_click_param = query.get("one_click")
        instant_param = query.get("instant")
        triggers_param = query.get("has_triggers")
        paged = search_and_paginate_catalog(
            apps,
            query=query.get("q") or "",
            category=query.get("category") or "",
            auth_mode=query.get("auth_mode") or "",
            auth=query.get("auth") or "",
            one_click=(one_click_param == "true")
            if one_click_param is not None
            else None,
            instant=(instant_param == "true") if instant_param is not None else None,
            intent=query.get("intent") or "",
            has_triggers=(
                (triggers_param == "true") if triggers_param is not None else None
            ),
            sort=query.get("sort") or "popular",
            page=page_num,
            limit=limit,
            rest_runtime_configured=_rest_runtime_configured(),
            pre_enriched=has_pre_enriched,
        )

        pricing_summaries = managed_tool_pricing.get_all_managed_pricing_summaries()
        add_catalog_ok = _add_catalog_available()
        page_results = [
            _overlay_managed_pricing(
                item if add_catalog_ok else _strip_sign_in_offers(item),
                pricing_summaries,
            )
            for item in paged["results"]
        ]

        return Response(
            {
                "count": paged["count"],
                "next": str(paged["next"]) if paged["next"] is not None else None,
                "previous": (
                    str(paged["previous"]) if paged["previous"] is not None else None
                ),
                "total_pages": paged["total_pages"],
                "current_page": paged["page"],
                "results": _with_connect_facts(org, page_results),
                "catalog": {
                    "version": bundle["version"],
                    "sha256": bundle["sha256"],
                    "source_commit": bundle["source_commit"],
                },
            }
        )


class ConnectorCatalogAppView(_ConnectorCatalogBaseView):
    @validated_request(
        responses={200: ConnectorCatalogAppResponseSerializer, **_ERRORS}
    )
    def get(self, request, app_id: str):
        org, err = self._require_org_member(request)
        if err is not None:
            return err

        bundle = _load_catalog_bundle()
        apps_by_id = {app["id"]: app for app in bundle["apps"]}
        # A retired twin id (for example grafana-mcp) resolves to the app that
        # replaced it, so old links and connections open the product's card.
        app, chain = resolve_app_alias(app_id, apps_by_id)
        if app is None or is_sunset_app(app):
            return self.gm.not_found(f"Connector app '{app_id}' not found.")
        servers_by_app = _server_cards(org, request.user, apps_by_id)
        connected_ids = _connected_app_ids(org, apps_by_id, servers_by_app)
        runtime_flag = _rest_runtime_configured()
        enriched_by_id = bundle.get("enriched_by_id")
        if isinstance(enriched_by_id, Mapping) and app["id"] in enriched_by_id:
            base_app = enriched_by_id[app["id"]]
        else:
            base_app = enrich_app_one_click(
                _apply_effective_managed_readiness(
                    app, rest_runtime_configured=runtime_flag
                ),
                rest_runtime_configured=runtime_flag,
            )
        if not _add_catalog_available():
            base_app = _strip_sign_in_offers(base_app)
        detail_pricing = managed_tool_pricing.get_managed_pricing_summary(app["id"])
        effective_app = (
            _overlay_managed_pricing(base_app, {app["id"]: detail_pricing})
            if detail_pricing is not None
            else dict(base_app)
        )
        result = {
            **effective_app,
            "connected": effective_app["id"] in connected_ids,
            **(
                {"servers": servers_by_app[app["id"]]}
                if app["id"] in servers_by_app
                else {}
            ),
        }
        result = _with_connect_facts(org, [result])[0]
        if chain:
            result["resolved_from"] = app_id
        return self.gm.success_response(result)


class ConnectorVirtualBundleRequestSerializer(serializers.Serializer):
    slug = serializers.RegexField(r"^[a-z0-9][a-z0-9_-]{1,47}$")
    title = serializers.CharField(
        max_length=120, required=False, allow_blank=True, default=""
    )
    name = serializers.CharField(
        max_length=120, required=False, allow_blank=True, default=""
    )
    description = serializers.CharField(
        max_length=300, required=False, allow_blank=True, default=""
    )
    connectors = serializers.ListField(
        child=serializers.CharField(min_length=1, max_length=64),
        min_length=1,
        max_length=32,
    )
    mode = serializers.ChoiceField(
        choices=["search", "direct", "router"], required=False, default="search"
    )
    require_approval_for_write = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text=(
            "Whether write and destructive tools need approval. Left out: a "
            "bundle that is saved already keeps its rule, a new one asks for "
            "approval. False keeps a weaker rule, and is refused for a bundle "
            'that has this one, unless approval_policy is {"mode": "none"}.'
        ),
    )
    approval_policy = serializers.DictField(
        required=False,
        help_text=(
            '{"mode": "none"} next to require_approval_for_write false takes '
            "away the approval rule the bundle has: its tools then run without "
            "approval, except those that the own server of a connector lists."
        ),
    )
    allowed_groups = serializers.ListField(
        child=serializers.CharField(min_length=1, max_length=128),
        required=False,
        allow_empty=True,
        max_length=64,
    )


class ConnectorVirtualBundleSummarySerializer(serializers.Serializer):
    slug = serializers.CharField()
    virtual_server_id = serializers.CharField(allow_null=True, required=False)
    endpoint_path = serializers.CharField()
    title = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    members = serializers.ListField(child=serializers.CharField())
    mode = serializers.CharField()
    require_approval_for_write = serializers.BooleanField()
    approval = serializers.DictField(required=False)
    allowed_groups = serializers.ListField(
        child=serializers.CharField(), required=False
    )


class ConnectorVirtualBundleResultSerializer(ConnectorVirtualBundleSummarySerializer):
    closed_tools = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Tools that the bundle refuses since this save, to everybody or to "
            "somebody. Written as connector/tool, some with a star."
        ),
    )
    waiting_tools = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Tools that this save put on the bundle's approval list, because the own "
            "server of their connector lists them. Written like closed_tools."
        ),
    )
    version = serializers.IntegerField()
    gateway_synced = serializers.BooleanField()
    gateway_warning = serializers.CharField(required=False)


class ConnectorVirtualBundleListResultSerializer(serializers.Serializer):
    bundles = ConnectorVirtualBundleSummarySerializer(many=True)


class ConnectorVirtualBundleListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorVirtualBundleListResultSerializer()


class ConnectorVirtualBundleResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorVirtualBundleResultSerializer()


class ConnectorVirtualBundleView(_ConnectorCatalogBaseView):
    """GET/POST ``/agentcc/connectors/virtual-bundles/`` — list or persist
    multi-connector Virtual MCP bundles at ``/mcp/v/<slug>``.
    """

    def get_permissions(self):
        permissions = list(super().get_permissions())
        if getattr(getattr(self, "request", None), "method", "") == "POST":
            permissions.extend([IsOrgGatewayAdmin(), RefusesSupportSession()])
        return permissions

    @validated_request(
        responses={200: ConnectorVirtualBundleListResponseSerializer, **_BUNDLE_ERRORS}
    )
    def get(self, request):
        org, err = self._require_org_member(request)
        if err is not None:
            return err
        return self.gm.success_response(
            {
                "bundles": virtual_bundles.list_virtual_bundles(
                    org,
                    user=request.user,
                    is_admin=may_change_gateway(request.user, org),
                )
            }
        )

    @validated_request(
        request_serializer=ConnectorVirtualBundleRequestSerializer,
        responses={200: ConnectorVirtualBundleResponseSerializer, **_BUNDLE_ERRORS},
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request):
        org, err = self._require_org_member(request)
        if err is not None:
            return err

        data = request.validated_data
        # Not named by either field: None, and the service keeps what is there.
        req_write = data.get("require_approval_for_write")
        policy = data.get("approval_policy") or {}
        policy_mode = str(policy.get("mode") or "").lower()
        if req_write is None and "mode" in policy:
            req_write = policy_mode in {"write", "writes", "destructive"}

        try:
            result = virtual_bundles.save_virtual_bundle(
                org,
                slug=data["slug"],
                title=data.get("title") or data.get("name") or "",
                description=data.get("description", ""),
                connectors=data["connectors"],
                # The default is for a new bundle: one that is there keeps its mode.
                mode=data["mode"] if "mode" in request.data else None,
                require_approval_for_write=req_write,
                take_approval_away=policy_mode == "none",
                allowed_groups=data.get("allowed_groups"),
                actor=request.user,
            )
        except virtual_bundles.VirtualBundleError as exc:
            return self.gm.custom_error_response(
                exc.status_code, str(exc), code=exc.code
            )
        except virtual_bundles.OrgConfigRejected as exc:
            return self.gm.bad_request(str(exc))

        return self.gm.success_response(result)


def _effective_provider_credential_card(
    provider: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Build the effective ``credential`` card for a non-managed provider
    without mutating the cached catalog record."""
    existing = provider.get("credential")
    if isinstance(existing, Mapping) and existing:
        return dict(existing)

    auth = provider.get("auth")
    if not isinstance(auth, Mapping) or not auth.get("kind"):
        return None

    from agentcc.services import connector_catalog as _catalog_service

    discovered = _catalog_service.oauth2_by_discovery(
        provider
    ) or _catalog_service.oauth2_by_org_app(provider)
    rest = str(provider.get("kind") or "").strip().lower() == "rest"
    try:
        plan = _catalog_service._credential_plan(
            auth,
            discovered=discovered,
            rest=rest,
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        plan = None
    if isinstance(plan, _catalog_service.CredentialPlan):
        return plan.card()

    kind = str(auth.get("kind") or "").strip().lower()
    if kind == "none":
        return {"mode": "none", "kind": "none"}
    if kind in ("oauth", "oauth2", "mcp_oauth"):
        card: dict[str, Any] = {
            "mode": "per_user",
            "kind": "oauth",
            "label": str(auth.get("label") or "OAuth account"),
        }
        if auth.get("help"):
            card["help"] = str(auth["help"])
        help_url = auth.get("helpUrl") or auth.get("help_url")
        if help_url:
            card["help_url"] = str(help_url)
        return card
    if kind in ("api_key", "bearer", "basic", "service_account"):
        parts = auth.get("credentialParts")
        secret_part = (
            next(
                (
                    p
                    for p in parts
                    if isinstance(p, Mapping)
                    and (p.get("secret") is True or p.get("kind") == "secret")
                ),
                None,
            )
            if isinstance(parts, list)
            else None
        )
        part_map = secret_part if isinstance(secret_part, Mapping) else {}
        card = {
            "mode": "shared",
            "kind": kind,
            "label": str(part_map.get("label") or auth.get("label") or ""),
            "help": str(part_map.get("help") or auth.get("help") or ""),
            "help_url": str(
                part_map.get("helpUrl")
                or part_map.get("help_url")
                or auth.get("helpUrl")
                or auth.get("help_url")
                or ""
            ),
        }
        if part_map.get("in"):
            card["in"] = str(part_map["in"])
        if part_map.get("name"):
            card["name"] = str(part_map["name"])
        return card
    return None


def _sign_in_card(app_id: str, provider: Mapping[str, Any]) -> dict[str, Any]:
    """What the page needs to set up a provider that people sign in to, from the
    plan it is added with: that this deployment serves it, whose account it can
    be, and its address. Empty for any other provider, for one that cannot be
    added, and while upstream sign-in is switched off."""
    if not mcp_features.enabled(mcp_features.UPSTREAM_OAUTH):
        return {}
    from agentcc.services import connector_catalog as _catalog_service

    if not _catalog_service._mcp_oauth(provider):
        return {}
    if not _catalog_service._provider_visible(app_id, provider):
        return {}
    try:
        entry = _catalog_service.load_bundle().apps.get(app_id)
    except _catalog_service.ConnectorCatalogError:
        return {}  # nothing can be added without the catalogue, so offer nothing
    plan = entry.plans.get(str(provider.get("id"))) if entry is not None else None
    if not isinstance(plan, _catalog_service.Plan):
        return {}
    return {
        name: plan.card[name]
        for name in (
            "catalog_ref",
            "account_modes",
            "url_template",
            "url_variables",
            "connect",
        )
        if name in plan.card
    }


def _annotate_managed_provider_readiness(
    app_id: str,
    provider: Mapping[str, Any],
    *,
    rest_runtime_configured: bool | None = None,
) -> dict[str, Any]:
    """Attach per-provider ``credential`` and ``managed_ready`` metadata
    without mutating cached catalog entries."""
    if not managed_catalog.is_managed_vendor_provider(provider):
        result = dict(provider)
        card = _effective_provider_credential_card(provider)
        if card is not None:
            result["credential"] = card
        return {**result, **_sign_in_card(app_id, provider)}

    problem = managed_catalog.managed_provider_readiness_problem(
        app_id,
        provider,
        rest_runtime_configured=rest_runtime_configured,
    )
    existing_connect = provider.get("connect")
    connect_blocked = (
        isinstance(existing_connect, Mapping)
        and existing_connect.get("served") is False
    )
    is_ready = problem is None and not connect_blocked

    spec = managed_catalog.managed_vendor_spec(provider) or {}
    existing_cred = provider.get("credential")
    cred: dict[str, Any] = (
        dict(existing_cred) if isinstance(existing_cred, Mapping) else {}
    )
    cred.setdefault("mode", "none")
    cred.setdefault("label", "Managed by Future AGI")
    if spec.get("managed_by"):
        cred.setdefault("managed_by", spec["managed_by"])
    if spec.get("billing_model"):
        cred.setdefault("billing_model", spec["billing_model"])
    cred["kind"] = managed_catalog.MANAGED_VENDOR_AUTH_KIND
    cred["managed_by_platform"] = True
    cred["managed_ready"] = is_ready

    connect: dict[str, Any] = (
        dict(existing_connect) if isinstance(existing_connect, Mapping) else {}
    )
    if is_ready:
        connect["served"] = True
        connect.setdefault("state", "ready")
        connect.pop("reason", None)
    else:
        connect["served"] = False
        connect.setdefault("state", "unavailable")
        if problem is not None:
            connect["reason"] = problem[0]

    return {
        **provider,
        "managed_ready": is_ready,
        "credential": cred,
        "connect": connect,
    }


def _apply_effective_managed_readiness(
    app: Mapping[str, Any],
    *,
    rest_runtime_configured: bool | None = None,
    clients: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Re-rank an app card against live managed-provider readiness and emit
    per-provider ``credential.kind="managed_vendor"`` + ``managed_ready`` so
    ``default_provider``, ``supports_managed_instant``, and frontend provider
    readiness checks reflect live server configuration."""
    app_id = str(app.get("id") or "")
    providers = [p for p in (app.get("providers") or []) if isinstance(p, dict)]
    has_managed = any(managed_catalog.is_managed_vendor_provider(p) for p in providers)
    if not has_managed:
        result = dict(app)
        if providers:
            result["providers"] = [
                _annotate_managed_provider_readiness(
                    app_id,
                    p,
                    rest_runtime_configured=rest_runtime_configured,
                )
                for p in providers
            ]
        return result

    runtime_flag = (
        rest_runtime_configured
        if rest_runtime_configured is not None
        else _rest_runtime_configured()
    )

    def _ready_fn(prov: Mapping[str, Any]) -> bool:
        existing_connect = prov.get("connect")
        if (
            isinstance(existing_connect, Mapping)
            and existing_connect.get("served") is False
        ):
            return False
        return managed_catalog.is_managed_provider_ready(
            app_id,
            prov,
            rest_runtime_configured=runtime_flag,
        )

    effective = filter_app_providers(
        app,
        rest_runtime_configured=runtime_flag,
        managed_ready_fn=_ready_fn,
        clients=clients,
    )
    eff_providers = [
        _annotate_managed_provider_readiness(
            app_id,
            p,
            rest_runtime_configured=runtime_flag,
        )
        for p in (effective.get("providers") or [])
        if isinstance(p, Mapping)
    ]
    effective["providers"] = eff_providers
    managed_ready = any(
        managed_catalog.is_managed_vendor_provider(p) and p.get("managed_ready") is True
        for p in eff_providers
    )
    default_id = effective.get("default_provider")
    default_record = next(
        (p for p in eff_providers if isinstance(p, dict) and p.get("id") == default_id),
        eff_providers[0] if eff_providers else None,
    )
    caps = managed_catalog.app_auth_capabilities(
        eff_providers,
        default_record,
        managed_ready=managed_ready,
    )
    effective.update(caps)
    return effective


class ConnectorAddRequestSerializer(serializers.Serializer):
    provider = serializers.CharField(
        max_length=64, required=False, allow_blank=True, allow_null=True
    )
    mode = serializers.ChoiceField(choices=["agent", "user"], required=False)
    url_variables = serializers.DictField(
        child=serializers.CharField(max_length=253), required=False, default=dict
    )
    part_values = serializers.DictField(
        child=serializers.CharField(max_length=253), required=False, default=dict
    )
    credential = serializers.JSONField(required=False, allow_null=True, default=None)
    credential_parts = serializers.DictField(
        child=serializers.CharField(max_length=512), required=False, allow_null=True
    )
    connection_scope = serializers.CharField(
        max_length=64, required=False, allow_blank=True, allow_null=True
    )
    probe = serializers.BooleanField(required=False, default=False)


class ConnectorAddVirtualServerSerializer(serializers.Serializer):
    slug = serializers.CharField()
    id = serializers.CharField()


class ConnectorAddToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    title = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    read_only = serializers.BooleanField()  # type: ignore[assignment]
    destructive = serializers.BooleanField()
    idempotent = serializers.BooleanField()
    open_world = serializers.BooleanField()
    gateway_posture = serializers.CharField()
    reason = serializers.CharField(allow_null=True)


class ConnectorAddBaselineSerializer(serializers.Serializer):
    tool_count = serializers.IntegerField()
    tools_hash = serializers.CharField()


class ConnectorAddProbeSerializer(ConnectorAddBaselineSerializer):
    ok = serializers.BooleanField()


class ConnectorAddResultSerializer(serializers.Serializer):
    server_id = serializers.CharField()
    app_id = serializers.CharField()
    provider = serializers.CharField()
    catalog_ref = serializers.CharField()
    url = serializers.CharField()
    managed_by_platform = serializers.BooleanField()
    billing_mode = serializers.CharField(allow_blank=True)
    version = serializers.IntegerField()
    gateway_synced = serializers.BooleanField()
    gateway_warning = serializers.CharField(required=False)
    app = serializers.CharField()
    mode = serializers.ChoiceField(choices=["agent", "user"])
    credential = serializers.JSONField(
        help_text="How the provider takes its credential, and whether one is "
        "connected; never a key."
    )
    virtual_server = ConnectorAddVirtualServerSerializer()
    tools = ConnectorAddToolSerializer(many=True)
    mcp_enabled = serializers.BooleanField()
    mcp_turned_on = serializers.BooleanField()
    url_variables = serializers.DictField(child=serializers.CharField())
    part_values = serializers.DictField(child=serializers.CharField(), required=False)
    baseline = ConnectorAddBaselineSerializer(
        required=False, help_text="The tools as first listed; absent for a sign-in."
    )
    start_url = serializers.CharField(required=False, allow_null=True)
    auth_mode = serializers.CharField(required=False)
    billing_model = serializers.CharField(required=False)
    platform_key_source = serializers.CharField(required=False)
    probe = ConnectorAddProbeSerializer(
        required=False, help_text="The listing again, for a request with probe."
    )


class ConnectorAddResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorAddResultSerializer()


class ConnectorRemoveResultSerializer(serializers.Serializer):
    app = serializers.CharField()
    removed_servers = serializers.ListField(child=serializers.CharField())
    removed_virtual_servers = serializers.ListField(child=serializers.CharField())
    revoked_credentials = serializers.ListField(child=serializers.CharField())
    version = serializers.IntegerField()
    gateway_synced = serializers.BooleanField()
    gateway_warning = serializers.CharField(required=False)


class ConnectorRemoveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorRemoveResultSerializer()


_ADD_ERRORS = dict.fromkeys(
    (400, 401, 403, 404, 409, 502, 503), AgentccErrorResponseSerializer
)


# --- Connector catalog parity views (part-values, connection-scope, router, parity-summary) ---
from agentcc.services import (  # noqa: E402
    connector_k2,
    connector_tool_listing,
    microsoft_connect_gate,
)

_PARITY_STATUS = (
    (_catalog_service.CatalogUnavailable, 503),
    (_catalog_service.ConnectorNotFound, 404),
    (_catalog_service.ConnectorInvalid, 400),
    (_catalog_service.ConnectorForbidden, 403),
    (_catalog_service.ConnectorConflict, 409),
    (_catalog_service.ConnectorListingFailed, 502),
)
_PARITY_ERRORS = {
    400: AgentccErrorResponseSerializer,
    403: AgentccErrorResponseSerializer,
    404: AgentccErrorResponseSerializer,
    409: AgentccErrorResponseSerializer,
    502: AgentccErrorResponseSerializer,
    503: AgentccErrorResponseSerializer,
}


def _catalog_refusal(gm, error):
    """The catalogue service's refusal, or the config writer's, as a response."""
    if isinstance(error, OrgConfigRejected):
        return with_rejection_param(gm.bad_request(error), error)
    status_code = next(code for kind, code in _PARITY_STATUS if isinstance(error, kind))
    return with_rejection_param(
        gm.custom_error_response(status_code, str(error), code=error.code),
        error,
    )


class _CatalogParityView(RefusesSupportWritesMixin, APIView):
    """Reads need a login in the org; writes an org gateway admin."""

    permission_classes = [IsAuthenticated]
    write_methods = frozenset({"POST", "PUT", "PATCH", "DELETE"})
    _gm = GeneralMethods()

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.request.method in self.write_methods:
            permissions.append(IsOrgGatewayAdmin())
        return permissions

    def _refused(self, error):
        return _catalog_refusal(self._gm, error)

    def _no_org(self):
        return self._gm.bad_request("Organization context is required")

    def _written(self, result, status=None):
        if not result["gateway_synced"]:
            result.setdefault("gateway_warning", GATEWAY_SYNC_FAILED_MESSAGE)
        if status is None:
            return self._gm.success_response(result)
        return self._gm.success_response(result, status=status)


def _submitted_key(data: Mapping[str, Any]) -> tuple[str | None, dict | None]:
    """The key of an add request: one value, or the parts of a two-part key.
    ``credential`` is the value itself, ``{"value": ...}`` or
    ``{"parts": {...}}``; ``credential_parts`` is the same parts."""
    credential = data.get("credential") or {}
    if isinstance(credential, str):
        credential = {"value": credential}
    parts = data.get("credential_parts") or None
    if not isinstance(credential, dict) or credential.keys() - {"value", "parts"}:
        raise _catalog_service.ConnectorInvalid(
            _catalog_service.CREDENTIAL_INVALID,
            "credential must be a string, or an object with 'value' or 'parts'.",
        )
    value, parts = credential.get("value"), credential.get("parts") or parts
    if not isinstance(value, str | None) or not isinstance(parts, dict | None):
        raise _catalog_service.ConnectorInvalid(
            _catalog_service.CREDENTIAL_INVALID,
            "credential.value must be a string, and credential.parts an object.",
        )
    return value, parts


# A refusal of a provider because it signs in.
_NEEDS_SIGN_IN = frozenset(
    {
        _catalog_service.OAUTH_APP_REQUIRED,
        _catalog_service.OAUTH_NOT_BUILT,
        _catalog_service.OAUTH_NOT_ENABLED,
        connector_k2.ORG_CLIENT_REQUIRED,
        microsoft_connect_gate.CODE,
    }
)


_NOT_LISTED = frozenset(
    {
        connector_tool_listing.GATEWAY_UNREACHABLE,
        connector_tool_listing.LISTING_FAILED,
        connector_tool_listing.CREDENTIAL_REJECTED,
    }
)


def _with_next_step(error, app_id: str, data: Mapping[str, Any]):
    """``error``, with what the caller can do about it, when that is known."""
    code = getattr(error, "code", None)
    if code in _NOT_LISTED:
        step = "Nothing was saved."
    elif code == _catalog_service.PARTS_NOT_APPLIED or (
        code in _NEEDS_SIGN_IN and not data.get("provider")
    ):
        usable = _catalog_service.providers_without_sign_in(app_id)
        if usable:
            step = f"Providers of {app_id} you can add: {', '.join(usable)}."
        elif code == _catalog_service.PARTS_NOT_APPLIED:
            step = "This is not supported yet."
        else:
            return error
    else:
        return error
    error.args = (f"{str(error).rstrip('.')}. {step}",)
    return error


class ConnectorAddView(_ConnectorCatalogBaseView, _CatalogParityView):
    """POST/DELETE ``/agentcc/connectors/apps/<app_id>/add/``: add or remove a
    catalog connector. It is served on its own virtual server only
    (``connector_catalog.add_connector``). An add lists the provider's tools
    through the gateway's probe, so it spends the probe's budget too."""

    def get_throttles(self):
        throttles = super().get_throttles()
        if self.request.method == "POST":
            throttles.append(MCPProbeOrgThrottle())
        return throttles

    @validated_request(
        request_serializer=ConnectorAddRequestSerializer,
        responses={
            200: ConnectorAddResponseSerializer,
            201: ConnectorAddResponseSerializer,
            **_ADD_ERRORS,
            429: AgentccErrorResponseSerializer,
        },
        request_methods=["POST"],
    )
    def post(self, request, app_id: str):
        org, err = self._require_org_member(request)
        if err is not None:
            return err

        bundle = _load_catalog_bundle()
        raw_app, _chain = resolve_app_alias(
            app_id, {app["id"]: app for app in bundle["apps"]}
        )
        if raw_app is None:
            try:
                _catalog_service.load_bundle()
            except _catalog_service.CatalogUnavailable as e:
                return self._refused(e)
            return self.gm.not_found(f"Connector app '{app_id}' not found.")
        canonical_app_id = str(raw_app["id"])
        card = _apply_effective_managed_readiness(raw_app)

        data = request.validated_data
        # The card's default provider after readiness filtering, when the
        # caller names none.
        provider_id = (data.get("provider") or "").strip() or str(
            card.get("default_provider") or ""
        ).strip()
        if not provider_id:
            return self.gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                f"No ready provider is available for '{canonical_app_id}'.",
                code=str(card.get("unavailable_reason") or "provider_unavailable"),
            )
        provider: Mapping[str, Any] = next(
            (p for p in card.get("providers") or [] if p.get("id") == provider_id), {}
        )
        managed = managed_catalog.is_managed_vendor_provider(provider)
        if managed:
            problem = managed_catalog.managed_provider_readiness_problem(
                canonical_app_id, provider
            )
            if problem is not None:
                code, message = problem
                return self.gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE, message, code=code
                )
        try:
            key, key_parts = _submitted_key(data)
            result = _catalog_service.add_connector(
                org,
                canonical_app_id,
                provider_id=provider_id,
                mode=data.get("mode"),
                url_variables=data["url_variables"],
                actor=request.user,
                credential=key,
                part_values=data["part_values"],
                credential_parts=key_parts,
            )
        except (_catalog_service.ConnectorCatalogError, OrgConfigRejected) as e:
            return self._refused(_with_next_step(e, canonical_app_id, data))
        except EncryptionKeyNotConfigured as e:
            return self.gm.bad_request(
                log_credential_write_refused(e, endpoint="connector_add")
            )
        # Where the platform's own key is kept is not the organization's to know.
        result.pop("platform_key_source", None)
        result["app_id"] = canonical_app_id
        result["managed_by_platform"] = managed
        result["billing_mode"] = "managed" if managed else "byok"
        if data["probe"] and "baseline" in result:
            result["probe"] = {"ok": True, **result["baseline"]}
        return self._written(result, status=drf_status.HTTP_201_CREATED)

    @validated_request(
        responses={200: ConnectorRemoveResponseSerializer, **_ADD_ERRORS},
    )
    def delete(self, request, app_id: str):
        org, err = self._require_org_member(request)
        if err is not None:
            return err

        bundle = _load_catalog_bundle()
        apps_by_id = {app["id"]: app for app in bundle["apps"]}
        raw_app, _chain = resolve_app_alias(app_id, apps_by_id)
        canonical_app_id = str(raw_app["id"]) if raw_app is not None else app_id
        # A server added under a retired id is listed on this app's card too.
        retired_ids = [
            app["id"]
            for app in bundle["apps"]
            if is_sunset_app(app)
            and (resolve_app_alias(app["id"], apps_by_id)[0] or {}).get("id")
            == canonical_app_id
        ]
        try:
            try:
                result = _catalog_service.remove_connector(
                    org,
                    canonical_app_id,
                    actor=request.user,
                    retired_ids=retired_ids,
                )
            except _catalog_service.ConnectorNotFound:
                if canonical_app_id == app_id:
                    raise
                # Added under the id that another app has since replaced.
                result = _catalog_service.remove_connector(
                    org, app_id, actor=request.user
                )
        except (_catalog_service.ConnectorCatalogError, OrgConfigRejected) as e:
            return self._refused(e)
        return self._written(result)


class _StrictString(serializers.CharField):
    """A JSON string as sent: a number or a boolean is refused, not coerced,
    and spaces are kept, so the catalog's own rules see the value as sent."""

    def __init__(self, **kwargs):
        kwargs.setdefault("trim_whitespace", False)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class ConnectorPartValuesRequestSerializer(serializers.Serializer):
    """Every customer-set part of the provider, with its value."""

    part_values = serializers.DictField(child=_StrictString())


class ConnectorPartValuesResultSerializer(serializers.Serializer):
    app = serializers.CharField()
    provider = serializers.CharField()
    catalog_ref = serializers.CharField()
    server_id = serializers.CharField()
    part_values = serializers.DictField(child=serializers.CharField())
    credential_detached = serializers.BooleanField(
        help_text="True when the edit changed a host selector, so the stored key "
        "was detached and must be entered again; false for an edit of "
        "organization IDs or slugs, which keeps it."
    )
    version = serializers.IntegerField()
    gateway_synced = serializers.BooleanField()
    gateway_warning = serializers.CharField(required=False)


class ConnectorPartValuesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorPartValuesResultSerializer()


class ConnectorConnectionScopeRequestSerializer(serializers.Serializer):
    connection_scope = serializers.ChoiceField(choices=["personal", "workspace"])


class ConnectorConnectionScopeResultSerializer(serializers.Serializer):
    app = serializers.CharField()
    server_id = serializers.CharField()
    connection_scope = serializers.ChoiceField(choices=["personal", "workspace"])
    credential_mode = serializers.ChoiceField(choices=["per_user", "shared"])
    version = serializers.IntegerField()
    gateway_synced = serializers.BooleanField()
    gateway_warning = serializers.CharField(required=False)


class ConnectorConnectionScopeResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorConnectionScopeResultSerializer()


class ConnectorToolRouterQuerySerializer(serializers.Serializer):
    q = serializers.CharField(max_length=256, required=True)
    top_k = serializers.IntegerField(
        min_value=1, max_value=50, required=False, default=8
    )
    vertical = serializers.RegexField(r"^[a-z_]{1,32}$", required=False)
    read_only = serializers.ChoiceField(choices=["true", "false"], required=False)  # type: ignore[assignment]


class ConnectorPartValuesView(_CatalogParityView):
    """Replace an added connector's customer-set part values, after one
    successful probe with them. An edit calls the gateway's probe, so it
    spends the probe's budget too."""

    write_methods = frozenset({"PUT"})

    def get_throttles(self):
        throttles = super().get_throttles()
        if self.request.method == "PUT":
            throttles.append(MCPProbeOrgThrottle())
        return throttles

    @validated_request(
        request_serializer=ConnectorPartValuesRequestSerializer,
        responses={200: ConnectorPartValuesResponseSerializer, **_PARITY_ERRORS},
        request_methods=["PUT"],
        reject_unknown_fields=True,
    )
    def put(self, request, app_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._no_org()
        try:
            result = _catalog_service.edit_part_values(
                org,
                app_id,
                part_values=request.validated_data["part_values"],
                actor=request.user,
            )
        except (_catalog_service.ConnectorCatalogError, OrgConfigRejected) as e:
            return self._refused(e)
        return self._written(result)


class ConnectorConnectionScopeView(_CatalogParityView):
    """PATCH ``/agentcc/connectors/apps/<app_id>/connection/`` — switch a
    connected app between Personal (``per_user``) and Workspace (``shared``) scope.
    """

    write_methods = frozenset({"PATCH"})

    @validated_request(
        request_serializer=ConnectorConnectionScopeRequestSerializer,
        responses={200: ConnectorConnectionScopeResponseSerializer, **_PARITY_ERRORS},
        request_methods=["PATCH"],
        reject_unknown_fields=True,
    )
    def patch(self, request, app_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._no_org()
        try:
            result = _catalog_service.update_connection_scope(
                org,
                app_id,
                connection_scope=request.validated_data["connection_scope"],
                actor=request.user,
            )
        except (_catalog_service.ConnectorCatalogError, OrgConfigRejected) as e:
            return self._refused(e)
        return self._written(result)


class ConnectorToolRouterView(_CatalogParityView):
    """Dynamic BM25-IDF tool routing over catalog-listed connector tool schemas."""

    def get(self, request):
        serializer = ConnectorToolRouterQuerySerializer(data=request.query_params)
        if not serializer.is_valid():
            return self._gm.bad_request(
                {
                    "message": "Invalid tool router parameters.",
                    "errors": serializer.errors,
                }
            )
        params = serializer.validated_data
        result = _tool_router.get_connector_tool_router().route(
            params["q"],
            top_k=params.get("top_k", 8),
            vertical=params.get("vertical"),
            read_only_only=params.get("read_only") == "true",
        )
        return self._gm.success_response(result)


class ConnectorParitySummaryView(_CatalogParityView):
    """Return catalog scale and category breakdown across all enterprise connectors."""

    def get(self, request):
        return self._gm.success_response(
            _tool_router.get_connector_tool_router().parity_summary()
        )


_QUICK_CONNECT_ERRORS = dict.fromkeys(
    (400, 401, 403, 404, 409, 502, 503), AgentccErrorResponseSerializer
)


class ConnectorQuickConnectView(_ConnectorCatalogBaseView):
    """POST ``/agentcc/connectors/apps/<app_id>/quick-connect/`` — true 1-click
    connector provisioning and OAuth start in a single HTTP round-trip.
    """

    authentication_classes = [PersonalConnectionAuthentication]
    permission_classes = [IsAuthenticated, IsIndividualPrincipal, RefusesSupportSession]

    @validated_request(
        request_serializer=ConnectorQuickConnectRequestSerializer,
        responses={
            200: ConnectorQuickConnectResponseSerializer,
            **_QUICK_CONNECT_ERRORS,
        },
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request, app_id: str):
        org, err = self._require_org_member(request)
        if err is not None:
            return err

        data = request.validated_data
        try:
            outcome = quick_connect_service.quick_connect(
                org,
                request.user,
                app_id,
                provider_id=data.get("provider_id"),
                scope=data.get("scope"),
                url_variables=data.get("url_variables") or {},
                return_to=data.get("return_to"),
                individual_authenticated=True,
            )
        except quick_connect_service.QuickConnectError as exc:
            return self.gm.custom_error_response(exc.status, str(exc), code=exc.code)
        except OrgConfigRejected as exc:
            return self.gm.bad_request(str(exc))
        except EncryptionKeyNotConfigured as exc:
            return self.gm.bad_request(
                log_credential_write_refused(exc, endpoint="connector_quick_connect")
            )

        response = self.gm.success_response(outcome.payload)
        response["Cache-Control"] = "no-store"
        if outcome.cookie is not None:
            response.set_cookie(
                outcome.cookie.name,
                outcome.cookie.value,
                max_age=outcome.cookie.max_age,
                path="/",
                secure=True,
                httponly=True,
                samesite="Lax",
            )
        if outcome.context_cookie is not None:
            response.set_cookie(
                outcome.context_cookie.name,
                outcome.context_cookie.value,
                max_age=outcome.context_cookie.max_age,
                path="/",
                secure=True,
                httponly=True,
                samesite="Lax",
            )
        return response


class ConnectorManagedPageView(_ConnectorCatalogBaseView):
    """GET ``/agentcc/connectors/apps/<app_id>/managed/`` — secret-free
    dedicated Managed MCP page state, posture, endpoint, and saved tool policy.
    """

    @validated_request(
        responses={200: ConnectorManagedPageResponseSerializer, **_ERRORS}
    )
    def get(self, request, app_id: str):
        org, err = self._require_org_member(request)
        if err is not None:
            return err

        bundle = _load_catalog_bundle()
        try:
            result = managed_page_service.get_managed_connector_page(
                org,
                request.user,
                app_id,
                catalog_bundle=bundle,
            )
        except managed_page_service.ManagedConnectorNotConnected as exc:
            response = self.gm.custom_error_response(
                exc.status, str(exc), code=exc.code
            )
            response["Cache-Control"] = "no-store"
            return response

        response = self.gm.success_response(result)
        response["Cache-Control"] = "no-store"
        return response
