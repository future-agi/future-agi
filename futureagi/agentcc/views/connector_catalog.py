"""Read-only connector catalog API under ``/agentcc/connectors/catalog/``.

Serves the organization's browsable connector catalog with dead-host filtering,
OAuth-first provider ranking, search, and pagination backed by
``agentcc.services.connector_catalog_filter`` and the org's connected MCP
server state.
"""

from __future__ import annotations

import copy
import gzip
import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from django.db import transaction
from django.db.models import Max
from rest_framework import serializers
from rest_framework import status as drf_status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.org_config_defaults import (
    default_cost_tracking_config,
    normalize_cost_tracking_config,
)
from agentcc.permissions import IsOrgGatewayAdmin
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services import connector_virtual_bundles as virtual_bundles
from agentcc.services import managed_connector_catalog as managed_catalog
from agentcc.services.config_push import push_org_config
from agentcc.services.connector_catalog_filter import (
    filter_app_providers,
    is_rest_provider,
    resolve_app_alias,
    search_and_paginate_catalog,
)
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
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
_CACHED_KEY: tuple[str, int, int, bool | None] | None = None
_CACHED_BUNDLE: dict[str, Any] | None = None

_ERRORS = dict.fromkeys((400, 401, 403, 404), AgentccErrorResponseSerializer)
_BUNDLE_ERRORS = dict.fromkeys(
    (400, 401, 403, 404, 409), AgentccErrorResponseSerializer
)


def _rest_runtime_configured() -> bool | None:
    """Return True when this process knows the REST connectors runtime is wired.

    ``AGENTCC_CONNECTORS_RUNTIME_URL`` is read by the Go connectors service;
    deployments need not pass it to the backend. An unset value therefore
    means "unknown", not "absent", and the catalog fails open (``None``) so
    REST-only apps stay connectable instead of being held as coming soon.
    """
    if (os.environ.get("AGENTCC_CONNECTORS_RUNTIME_URL") or "").strip():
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
    key = (str(path), stat.st_mtime_ns, stat.st_size, runtime_configured)
    with _CACHE_LOCK:
        if _CACHED_KEY == key and _CACHED_BUNDLE is not None:
            return _CACHED_BUNDLE

    try:
        raw = _read_bundle_json(path)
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
            AgentccOrgConfig.objects.filter(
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
            elif raw_healthy is False or raw_error:
                healthy = False
                reachable = False
                discovered = False
                status = "unreachable" if enabled else "disabled"

        card = {
            "server_id": server_key,
            "catalog_ref": catalog_ref,
            "provider": prov_ref or str(cfg.get("provider") or ""),
            "credential_mode": str(cfg.get("credential_mode") or ""),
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
    connected: set[str] = set()
    for app_id, server_cards in by_app.items():
        if any(
            s.get("enabled") and s.get("reachable") is not False for s in server_cards
        ):
            connected.add(app_id)
    return connected


class ConnectorCatalogQuerySerializer(serializers.Serializer):
    category = serializers.RegexField(r"^[a-z][a-z0-9-]{0,31}$", required=False)
    q = serializers.CharField(max_length=100, required=False)
    kind = serializers.CharField(max_length=64, required=False)
    tier = serializers.CharField(max_length=32, required=False)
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
        servers_by_app = _org_catalog_servers_by_app(org, apps_by_id)
        connected_ids = _connected_app_ids(org, apps_by_id, servers_by_app)
        vault_slots = managed_catalog.active_managed_vault_slots()
        apps = [
            {
                **_apply_effective_managed_readiness(
                    app, active_vault_slots=vault_slots
                ),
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
                "results": paged["results"],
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
        if app is None:
            return self.gm.not_found(f"Connector app '{app_id}' not found.")
        servers_by_app = _org_catalog_servers_by_app(org, apps_by_id)
        connected_ids = _connected_app_ids(org, apps_by_id, servers_by_app)
        vault_slots = managed_catalog.active_managed_vault_slots()
        effective_app = _apply_effective_managed_readiness(
            app, active_vault_slots=vault_slots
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
            {"bundles": virtual_bundles.list_virtual_bundles(org)}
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
                actor=request.user,
            )
        except virtual_bundles.VirtualBundleError as exc:
            return self.gm.custom_error_response(
                exc.status_code, str(exc), code=exc.code
            )
        except virtual_bundles.OrgConfigRejected as exc:
            return self.gm.bad_request(str(exc))

        return self.gm.success_response(result)


_CONNECTORS_HOST_RE = re.compile(r"https?://\{connectorsHost\}", re.IGNORECASE)
_URL_VAR_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SERVER_ID_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")


def _apply_effective_managed_readiness(
    app: dict[str, Any],
    *,
    active_vault_slots: set[str] | None = None,
    rest_runtime_configured: bool | None = None,
) -> dict[str, Any]:
    """Re-rank an app card against live managed-provider readiness so
    ``default_provider`` and ``supports_managed_instant`` reflect whether
    platform keys, the gateway managed-key channel, and REST runtime are wired."""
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

    def _ready_fn(prov: dict[str, Any]) -> bool:
        return managed_catalog.is_managed_provider_ready(
            app_id,
            prov,
            active_vault_slots=active_vault_slots,
            rest_runtime_configured=runtime_flag,
        )

    effective = filter_app_providers(
        app,
        rest_runtime_configured=runtime_flag,
        managed_ready_fn=_ready_fn,
    )
    eff_providers = effective.get("providers") or []
    managed_ready = any(
        managed_catalog.is_managed_vendor_provider(p) and _ready_fn(p)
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


def _render_provider_url(
    provider: dict[str, Any],
    url_variables: dict[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve a provider's upstream MCP URL, substituting ``{connectorsHost}``
    from ``AGENTCC_CONNECTORS_RUNTIME_URL`` for REST providers."""
    transport = provider.get("transport")
    raw_url = ""
    if isinstance(transport, dict):
        raw_url = str(transport.get("url") or "").strip()
    if not raw_url:
        raw_url = str(provider.get("url") or "").strip()
    if not raw_url:
        return None, "Provider has no configured transport URL."

    if "{connectorsHost}" in raw_url or "{connectorshost}" in raw_url.lower():
        runtime_url = managed_catalog.connectors_runtime_url()
        if not runtime_url:
            return None, "AGENTCC_CONNECTORS_RUNTIME_URL is not configured."
        raw_url = _CONNECTORS_HOST_RE.sub(runtime_url, raw_url)
        raw_url = raw_url.replace("{connectorsHost}", runtime_url)

    provided = url_variables or {}

    def _sub_var(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in provided and str(provided[name]).strip():
            return str(provided[name]).strip()
        return match.group(0)

    rendered = _URL_VAR_RE.sub(_sub_var, raw_url)
    if _URL_VAR_RE.search(rendered):
        return None, "Missing required URL variable for connector provider."
    return rendered, None


def _persist_org_mcp_server(
    org,
    *,
    server_id: str,
    server_entry: dict[str, Any],
    actor,
    change_description: str,
) -> tuple[AgentccOrgConfig, bool]:
    """Atomically write ``mcp.servers[server_id]`` to a new active
    ``AgentccOrgConfig`` version and push it to the gateway."""
    with transaction.atomic():
        active_config = (
            AgentccOrgConfig.no_workspace_objects.select_for_update()
            .filter(organization=org, is_active=True, deleted=False)
            .first()
        )
        max_version = (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, deleted=False
            ).aggregate(Max("version"))["version__max"]
            or 0
        )
        next_version = max_version + 1
        if active_config is None:
            mcp_cfg: dict[str, Any] = {}
            new_config = AgentccOrgConfig(
                organization=org,
                version=next_version,
                is_active=True,
                cost_tracking=default_cost_tracking_config(),
                created_by=actor,
                change_description=change_description,
            )
        else:
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).update(is_active=False)
            mcp_cfg = (
                copy.deepcopy(active_config.mcp)
                if isinstance(active_config.mcp, dict)
                else {}
            )
            new_config = AgentccOrgConfig(
                organization=org,
                version=next_version,
                guardrails=active_config.guardrails,
                routing=active_config.routing,
                cache=active_config.cache,
                rate_limiting=active_config.rate_limiting,
                budgets=active_config.budgets,
                cost_tracking=normalize_cost_tracking_config(
                    active_config.cost_tracking
                ),
                ip_acl=active_config.ip_acl,
                alerting=active_config.alerting,
                privacy=active_config.privacy,
                tool_policy=active_config.tool_policy,
                mcp=mcp_cfg,
                a2a=active_config.a2a,
                audit=active_config.audit,
                model_database=active_config.model_database,
                model_map=active_config.model_map,
                is_active=True,
                created_by=actor,
                change_description=change_description,
            )

        mcp_cfg["enabled"] = True
        if not isinstance(mcp_cfg.get("access"), dict):
            mcp_cfg["access"] = {"default": "allow"}
        raw_servers = mcp_cfg.get("servers")
        servers: dict[str, Any] = (
            dict(raw_servers) if isinstance(raw_servers, dict) else {}
        )
        servers[server_id] = server_entry
        mcp_cfg["servers"] = servers
        raw_vservers = mcp_cfg.get("virtual_servers")
        vservers: dict[str, Any] = (
            copy.deepcopy(raw_vservers) if isinstance(raw_vservers, dict) else {}
        )
        default_vs = vservers.get("default")
        if not isinstance(default_vs, dict):
            default_vs = {
                "members": [],
                "access": {"default_for_org": True},
            }
        members = list(default_vs.get("members") or [])
        if server_id not in members:
            members.append(server_id)
        default_vs["members"] = members
        access = default_vs.get("access")
        if not isinstance(access, dict):
            default_vs["access"] = {"default_for_org": True}
        else:
            access.setdefault("default_for_org", True)
        vservers["default"] = default_vs
        mcp_cfg["virtual_servers"] = vservers
        new_config.mcp = mcp_cfg
        new_config.save()

    synced = bool(push_org_config(str(org.id), new_config))
    return new_config, synced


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
    probe = serializers.DictField(required=False, allow_null=True)


class ConnectorAddResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorAddResultSerializer()


_ADD_ERRORS = dict.fromkeys(
    (400, 401, 403, 404, 409, 502, 503), AgentccErrorResponseSerializer
)


class ConnectorAddView(_ConnectorCatalogBaseView):
    """POST ``/agentcc/connectors/apps/<app_id>/add/`` — add a catalog connector
    (including Instant Managed / ``managed_vendor`` providers) to the org's MCP
    configuration and push it to the gateway."""

    def get_permissions(self):
        return [
            *super().get_permissions(),
            IsOrgGatewayAdmin(),
            RefusesSupportSession(),
        ]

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
        vault_slots = managed_catalog.active_managed_vault_slots()
        effective_app = _apply_effective_managed_readiness(
            raw_app, active_vault_slots=vault_slots
        )

        data = request.validated_data
        requested_provider = (data.get("provider") or "").strip()
        # Use the card's effective default provider after readiness filtering
        # when the caller omits an explicit provider choice.
        provider_id = requested_provider or str(
            effective_app.get("default_provider") or ""
        ).strip()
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
                active_vault_slots=vault_slots,
            )
            if problem is not None:
                code, message = problem
                return self.gm.custom_error_response(
                    drf_status.HTTP_503_SERVICE_UNAVAILABLE,
                    message,
                    code=code,
                )

        resolved_url, url_err = _render_provider_url(
            provider, data.get("url_variables") or {}
        )
        if url_err or not resolved_url:
            return self.gm.custom_error_response(
                drf_status.HTTP_503_SERVICE_UNAVAILABLE
                if is_rest_provider(provider)
                and not managed_catalog.connectors_runtime_url()
                else drf_status.HTTP_400_BAD_REQUEST,
                url_err or "Invalid connector transport URL.",
                code="connectors_runtime_unavailable"
                if is_rest_provider(provider)
                and not managed_catalog.connectors_runtime_url()
                else "invalid_transport_url",
            )

        transport_cfg = provider.get("transport")
        transport_kind = (
            str(transport_cfg.get("kind") or "http").strip().lower()
            if isinstance(transport_cfg, dict)
            else "http"
        )
        if transport_kind not in ("http", "sse"):
            transport_kind = "http"
        era = (
            str(transport_cfg.get("era") or "auto").strip()
            if isinstance(transport_cfg, dict)
            else "auto"
        ) or "auto"
        version = str(provider.get("version") or "1.0.0").strip() or "1.0.0"
        catalog_ref = f"{canonical_app_id}/{provider_id}@{version}"

        probe_result: dict[str, Any] | None = None
        if data.get("probe"):
            probe_payload: dict[str, Any] = {
                "org_id": str(org.id),
                "url": resolved_url,
                "transport": transport_kind,
                "catalog_ref": catalog_ref,
            }
            if is_managed:
                secret, _src = managed_catalog.resolve_platform_vendor_key(
                    canonical_app_id
                )
                if secret:
                    probe_payload["auth"] = {"type": "bearer", "value": secret}
            try:
                probe_result = get_gateway_client().mcp_probe(probe_payload)
            except GatewayClientError as exc:
                return self.gm.custom_error_response(
                    drf_status.HTTP_502_BAD_GATEWAY,
                    f"Gateway probe failed: {exc}",
                    code="gateway_probe_failed",
                )
            if isinstance(probe_result, dict) and probe_result.get("ok") is False:
                return self.gm.custom_error_response(
                    drf_status.HTTP_502_BAD_GATEWAY,
                    str(probe_result.get("error") or "Connector probe failed."),
                    code=str(probe_result.get("code") or "probe_failed"),
                )

        server_id = _SERVER_ID_CLEAN_RE.sub("-", canonical_app_id.lower()).strip("-_")
        if not server_id:
            server_id = "connector"

        server_entry: dict[str, Any] = {
            "url": resolved_url,
            "transport": transport_kind,
            "era": era,
            "catalog_ref": catalog_ref,
            "enabled": True,
        }
        if is_managed:
            server_entry["managed_by_platform"] = True
            server_entry["billing_mode"] = "managed"
        elif data.get("part_values"):
            server_entry["part_values"] = dict(data["part_values"])

        new_config, synced = _persist_org_mcp_server(
            org,
            server_id=server_id,
            server_entry=server_entry,
            actor=request.user,
            change_description=f"Add connector {canonical_app_id}/{provider_id}",
        )

        payload = {
            "server_id": server_id,
            "app_id": canonical_app_id,
            "provider": provider_id,
            "catalog_ref": catalog_ref,
            "url": resolved_url,
            "managed_by_platform": is_managed,
            "billing_mode": "managed" if is_managed else "byok",
            "version": new_config.version,
            "gateway_synced": synced,
            **({"probe": probe_result} if probe_result is not None else {}),
        }
        return Response(
            {"status": True, "result": payload},
            status=drf_status.HTTP_201_CREATED,
        )
