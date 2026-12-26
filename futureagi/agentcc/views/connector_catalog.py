"""Read-only connector catalog API under ``/agentcc/connectors/catalog/``.

Serves the organization's browsable connector catalog with dead-host filtering,
OAuth-first provider ranking, search, and pagination backed by
``agentcc.services.connector_catalog_filter`` and the org's connected MCP
server state.
"""

from __future__ import annotations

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
from agentcc.contracts.gateway_admin import MCPServerOrgConfig
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.permissions import IsOrgGatewayAdmin, may_change_gateway
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services import connector_catalog as _catalog_service
from agentcc.services import connector_tool_router as _tool_router
from agentcc.services import connector_virtual_bundles as virtual_bundles
from agentcc.services import managed_connector_catalog as managed_catalog
from agentcc.services.config_push import OrgConfigRejected
from agentcc.services.connector_catalog_filter import (
    filter_app_providers,
    is_sunset_app,
    resolve_app_alias,
    search_and_paginate_catalog,
)
from agentcc.services.connector_oauth_readiness import (
    installed_client_groups_fingerprint,
)
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from agentcc.services.org_config_writer import GATEWAY_SYNC_FAILED_MESSAGE
from agentcc.services.routing_key_rules import with_rejection_param
from agentcc.views.mcp_probe import MCPProbeOrgThrottle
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
_CACHED_KEY: tuple[str, int, int, bool | None, tuple[str, ...]] | None = None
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


def _load_catalog_bundle() -> dict[str, Any]:
    """Load and cache the connector catalog JSON bundle if present on disk."""
    global _CACHED_BUNDLE, _CACHED_KEY  # noqa: PLW0603 - module cache vars monkeypatched directly by tests

    path = _bundle_path()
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
    clients_fp = installed_client_groups_fingerprint()
    key = (str(path), stat.st_mtime_ns, stat.st_size, runtime_configured, clients_fp)
    with _CACHE_LOCK:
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
        )
        apps.append(entry)

    bundle = {
        "version": str(raw.get("version") or ""),
        "sha256": str(raw.get("sha256") or ""),
        "source_commit": str(raw.get("sourceCommit") or raw.get("source_commit") or ""),
        "apps": apps,
    }
    with _CACHE_LOCK:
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
    organization, apps_by_id: dict[str, dict[str, Any]] | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Return per-app configured MCP server cards enriched with live discovery status.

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
            raw_healthy = live.get("healthy")
            raw_error = str(live.get("last_error") or "").strip()
            raw_tools = live.get("tool_count")
            if isinstance(raw_tools, int) and raw_tools >= 0:
                tool_count = raw_tools
            refreshed_at = live.get("last_refreshed_at")
            if raw_healthy is True:
                healthy = True
                reachable = True
                discovered = tool_count > 0 or bool(refreshed_at)
                if discovered and isinstance(refreshed_at, str) and refreshed_at:
                    last_discovered_at = refreshed_at
                status = "healthy" if enabled else "disabled"
            elif raw_error or (
                raw_healthy is False
                and bool(refreshed_at)
                and _credential_mode(cfg).lower() != "per_user"
            ):
                # A reported error always means unreachable. A non-per_user
                # server that previously completed a refresh (last_refreshed_at
                # set) and later dropped to healthy=false is also unreachable
                # rather than silently staying configured/connected. Idle
                # per_user servers and never-refreshed shared servers with no
                # last_error stay "configured" and count as connected.
                healthy = False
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
    return {
        app_id
        for app_id, server_cards in by_app.items()
        if any(s.get("connected") for s in server_cards)
    }


def _server_cards(
    organization, user, apps_by_id: dict[str, dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """Per app, its servers: what the gateway reports of each, and what is
    saved for it. A server whose key the push does not send is not connected,
    whatever the gateway last reported."""
    by_app = _org_catalog_servers_by_app(organization, apps_by_id)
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
        apps_by_id = {app["id"]: app for app in bundle["apps"]}
        servers_by_app = _server_cards(org, request.user, apps_by_id)
        connected_ids = _connected_app_ids(org, apps_by_id, servers_by_app)
        apps = [
            {
                **_apply_effective_managed_readiness(app),
                "connected": app["id"] in connected_ids,
                **(
                    {"servers": servers_by_app[app["id"]]}
                    if app["id"] in servers_by_app
                    else {}
                ),
            }
            for app in bundle["apps"]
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

        paged = search_and_paginate_catalog(
            apps,
            query=query.get("q") or "",
            category=query.get("category") or "",
            auth_mode=query.get("auth_mode") or "",
            page=page_num,
            limit=limit,
            rest_runtime_configured=_rest_runtime_configured(),
        )

        return Response(
            {
                "count": paged["count"],
                "next": str(paged["next"]) if paged["next"] is not None else None,
                "previous": (
                    str(paged["previous"]) if paged["previous"] is not None else None
                ),
                "total_pages": paged["total_pages"],
                "current_page": paged["page"],
                "results": _with_connect_facts(org, paged["results"]),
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
        effective_app = _apply_effective_managed_readiness(app)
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
        required=False, allow_null=True, default=None
    )
    approval_policy = serializers.DictField(required=False)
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
        req_write = data.get("require_approval_for_write")
        if req_write is None:
            policy = data.get("approval_policy")
            if isinstance(policy, dict) and "mode" in policy:
                req_write = str(policy.get("mode") or "").lower() in {
                    "write",
                    "writes",
                    "destructive",
                }
            else:
                req_write = True

        try:
            result = virtual_bundles.save_virtual_bundle(
                org,
                slug=data["slug"],
                title=data.get("title") or data.get("name") or "",
                description=data.get("description", ""),
                connectors=data["connectors"],
                mode=data.get("mode", "search"),
                require_approval_for_write=bool(req_write),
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


def _annotate_managed_provider_readiness(
    app_id: str,
    provider: Mapping[str, Any],
    *,
    rest_runtime_configured: bool | None = None,
) -> dict[str, Any]:
    """Attach per-provider ``credential`` and ``managed_ready`` metadata for
    ``managed_vendor`` providers without mutating cached catalog entries."""
    if not managed_catalog.is_managed_vendor_provider(provider):
        return dict(provider)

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
) -> dict[str, Any]:
    """Re-rank an app card against live managed-provider readiness and emit
    per-provider ``credential.kind="managed_vendor"`` + ``managed_ready`` so
    ``default_provider``, ``supports_managed_instant``, and frontend provider
    readiness checks reflect live server configuration."""
    app_id = str(app.get("id") or "")
    providers = [p for p in (app.get("providers") or []) if isinstance(p, dict)]
    has_managed = any(managed_catalog.is_managed_vendor_provider(p) for p in providers)
    if not has_managed:
        return dict(app)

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


def _submitted_credential(
    credential: Any, parts: Any
) -> tuple[Any, dict[str, Any] | None]:
    """The add's ``(value, parts)``: ``credential`` is the key itself or an
    object with ``value`` or ``parts``; ``credential_parts`` adds to the parts.
    The service checks both; nothing sent is ``(None, None)``."""
    value = credential or None
    sent_parts: dict[str, Any] = {}
    if isinstance(credential, Mapping):
        value = credential.get("value")
        if isinstance(credential.get("parts"), Mapping):
            sent_parts.update(credential["parts"])
    if isinstance(parts, Mapping):
        sent_parts.update(parts)
    return value, sent_parts or None


class ConnectorAddRequestSerializer(serializers.Serializer):
    provider = serializers.CharField(
        max_length=64, required=False, allow_blank=True, allow_null=True
    )
    mode = serializers.ChoiceField(
        choices=["agent", "user"], required=False, default="agent"
    )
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
    probe = serializers.DictField(required=False, allow_null=True)
    app = serializers.CharField()
    mode = serializers.ChoiceField(choices=["agent", "user"])
    url_variables = serializers.DictField(child=serializers.CharField())
    part_values = serializers.DictField(child=serializers.CharField(), required=False)
    credential = serializers.DictField()
    virtual_server = serializers.DictField()
    tools = serializers.ListField(child=serializers.DictField())
    baseline = serializers.DictField(required=False)
    mcp_enabled = serializers.BooleanField()
    mcp_turned_on = serializers.BooleanField()
    auth_mode = serializers.CharField(required=False)
    billing_model = serializers.CharField(required=False)
    start_url = serializers.CharField(required=False, allow_null=True)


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


class ConnectorAddView(_ConnectorCatalogBaseView):
    """POST/DELETE ``/agentcc/connectors/apps/<app_id>/add/`` — add or remove a
    catalog connector (including Instant Managed / ``managed_vendor`` providers)
    on the org's MCP configuration and push it to the gateway."""

    def get_permissions(self):
        return [
            *super().get_permissions(),
            IsOrgGatewayAdmin(),
            RefusesSupportSession(),
        ]

    def get_throttles(self):
        throttles = super().get_throttles()
        if self.request.method == "POST":
            # An add calls the gateway's probe, so it spends its budget.
            throttles.append(MCPProbeOrgThrottle())
        return throttles

    @validated_request(
        request_serializer=ConnectorAddRequestSerializer,
        responses={
            200: ConnectorAddResponseSerializer,
            201: ConnectorAddResponseSerializer,
            **_ADD_ERRORS,
        },
        request_methods=["POST"],
    )
    def post(self, request, app_id: str):
        org, err = self._require_org_member(request)
        if err is not None:
            return err

        bundle = _load_catalog_bundle()
        apps_by_id = {app["id"]: app for app in bundle["apps"]}
        raw_app, _chain = resolve_app_alias(app_id, apps_by_id)
        if raw_app is None:
            return self.gm.not_found(f"Connector app '{app_id}' not found.")

        canonical_app_id = str(raw_app["id"])
        effective_app = _apply_effective_managed_readiness(raw_app)

        data = request.validated_data
        requested_provider = (data.get("provider") or "").strip()
        # Use the card's effective default provider after readiness filtering
        # when the caller omits an explicit provider choice.
        provider_id = (
            requested_provider
            or str(effective_app.get("default_provider") or "").strip()
        )
        if not provider_id:
            unavailable_code = str(
                effective_app.get("unavailable_reason") or "provider_unavailable"
            )
            return self.gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                f"No ready provider is available for '{canonical_app_id}'.",
                code=unavailable_code,
            )

        providers = [
            p for p in (effective_app.get("providers") or []) if isinstance(p, dict)
        ]
        provider = next((p for p in providers if p.get("id") == provider_id), None)
        if provider is None:
            return self.gm.not_found(
                f"Provider '{provider_id}' not found for connector '{canonical_app_id}'."
            )

        is_managed = managed_catalog.is_managed_vendor_provider(provider)
        supplied_cred = data.get("credential")
        supplied_cred_parts = data.get("credential_parts")

        if is_managed:
            if supplied_cred not in (None, "", {}) or supplied_cred_parts:
                return self.gm.custom_error_response(
                    drf_status.HTTP_400_BAD_REQUEST,
                    "This managed provider needs no user API key; select the API key provider instead.",
                    code="credential_not_taken",
                )
            problem = managed_catalog.managed_provider_readiness_problem(
                canonical_app_id,
                provider,
            )
            if problem is not None:
                code, message = problem
                return self.gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    message,
                    code=code,
                )

        credential, credential_parts = _submitted_credential(
            supplied_cred, supplied_cred_parts
        )
        try:
            # Lists the provider's tools with the key, then stores the key in
            # the vault and the connector in the config, in one write.
            result = _catalog_service.add_connector(
                org,
                canonical_app_id,
                provider_id=provider_id,
                mode=data.get("mode") or "agent",
                url_variables=data.get("url_variables") or {},
                actor=request.user,
                credential=credential,
                part_values=data.get("part_values") or None,
                credential_parts=credential_parts,
            )
        except (_catalog_service.ConnectorCatalogError, OrgConfigRejected) as exc:
            return _catalog_refusal(self.gm, exc)

        # Where the platform's own key is kept is not the organization's to know.
        result.pop("platform_key_source", None)
        payload = {
            **result,
            "app_id": canonical_app_id,
            "managed_by_platform": is_managed,
            "billing_mode": "managed" if is_managed else "byok",
        }
        if data.get("probe") and "baseline" in result:
            payload["probe"] = {"ok": True, **result["baseline"]}
        if not result["gateway_synced"]:
            payload.setdefault("gateway_warning", GATEWAY_SYNC_FAILED_MESSAGE)
        return Response(
            {"status": True, "result": payload},
            status=drf_status.HTTP_201_CREATED,
        )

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
            result = _catalog_service.remove_connector(
                org,
                canonical_app_id,
                actor=request.user,
                retired_ids=retired_ids,
            )
        except (_catalog_service.ConnectorCatalogError, OrgConfigRejected) as exc:
            return _catalog_refusal(self.gm, exc)
        if not result["gateway_synced"]:
            result.setdefault("gateway_warning", GATEWAY_SYNC_FAILED_MESSAGE)
        return self.gm.success_response(result)


# --- Connector catalog parity views (part-values, connection-scope, router, parity-summary) ---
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


class _CatalogParityView(APIView):
    """Reads need a login in the org; writes an org gateway admin."""

    permission_classes = [IsAuthenticated]
    write_methods = frozenset({"POST", "PUT", "PATCH", "DELETE"})
    _gm = GeneralMethods()

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.request.method in self.write_methods:
            permissions.append(IsOrgGatewayAdmin())  # type: ignore[attr-defined]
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
