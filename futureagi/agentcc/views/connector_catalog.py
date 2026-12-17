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
from pathlib import Path
from typing import Any

from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession
from agentcc.contracts.gateway_admin import MCPServerOrgConfig
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.permissions import IsOrgGatewayAdmin
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services import connector_virtual_bundles as virtual_bundles
from agentcc.services.connector_catalog_filter import (
    filter_app_providers,
    is_sunset_app,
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
        apps = [
            {
                **app,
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
        if app is None or is_sunset_app(app):
            return self.gm.not_found(f"Connector app '{app_id}' not found.")
        servers_by_app = _org_catalog_servers_by_app(org, apps_by_id)
        connected_ids = _connected_app_ids(org, apps_by_id, servers_by_app)
        result = {
            **app,
            "connected": app["id"] in connected_ids,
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
