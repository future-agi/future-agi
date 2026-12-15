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
from rest_framework.status import HTTP_201_CREATED
from rest_framework.views import APIView

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.permissions import IsOrgGatewayAdmin
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services import connector_catalog as catalog
from agentcc.services import connector_tool_router as tool_router
from agentcc.services.config_push import OrgConfigRejected
from agentcc.services.connector_catalog_filter import (
    filter_app_providers,
    resolve_app_alias,
    search_and_paginate_catalog,
)
from agentcc.services.mcp_credentials import MAX_SECRET_CHARS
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
_CACHED_KEY: tuple[str, int, int] | None = None
_CACHED_BUNDLE: dict[str, Any] | None = None

_ERRORS = dict.fromkeys((400, 401, 403, 404), AgentccErrorResponseSerializer)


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

    key = (str(path), stat.st_mtime_ns, stat.st_size)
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
            }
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


def _connected_app_ids(
    organization, apps_by_id: dict[str, dict[str, Any]] | None = None
) -> set[str]:
    """Return app IDs connected in the organization's active MCP config.

    With ``apps_by_id``, a connection made under a retired app id (a sunset
    twin such as ``grafana-mcp``) also marks the app that replaced it
    (``grafana``) as connected, so the product's card shows the connection.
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
        return set()
    if config_row is None or not isinstance(config_row.mcp, dict):
        return set()
    mcp_cfg = config_row.mcp
    servers = mcp_cfg.get("servers")
    if not isinstance(servers, dict):
        return set()
    connected: set[str] = set()
    for server_key, server_cfg in servers.items():
        if isinstance(server_key, str) and server_key:
            connected.add(server_key)
        if isinstance(server_cfg, dict):
            catalog_ref = server_cfg.get("catalog_ref")
            if isinstance(catalog_ref, dict):
                app_ref = catalog_ref.get("app") or catalog_ref.get("app_id")
                if isinstance(app_ref, str) and app_ref:
                    connected.add(app_ref)
    if apps_by_id:
        for app_id in list(connected):
            resolved, chain = resolve_app_alias(app_id, apps_by_id)
            if chain and resolved is not None:
                connected.add(str(resolved.get("id") or ""))
        connected.discard("")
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
        connected_ids = _connected_app_ids(org, apps_by_id)
        apps = [
            {
                **app,
                "connected": app["id"] in connected_ids,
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
        connected_ids = _connected_app_ids(org, apps_by_id)
        result = {
            **app,
            "connected": app["id"] in connected_ids,
        }
        if chain:
            result["resolved_from"] = app_id
        return self.gm.success_response(result)


# --- Gateway V2 / MCP Connector Add & Router Views ---


_ERRORS = dict.fromkeys((400, 403, 404, 409, 502, 503), AgentccErrorResponseSerializer)
_STATUS = (
    (catalog.CatalogUnavailable, 503),
    (catalog.ConnectorNotFound, 404),
    (catalog.ConnectorForbidden, 403),
    (catalog.ConnectorConflict, 409),
    (catalog.ConnectorInvalid, 400),
    (catalog.ConnectorListingFailed, 502),
)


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


class _CredentialValueSerializer(serializers.Serializer):
    """The org's secret for the provider, kept exactly as sent (the vault
    refuses surrounding spaces and control characters). Where it goes comes
    from the catalog, never from the request."""

    value = _StrictString(max_length=MAX_SECRET_CHARS, write_only=True, required=False)
    parts = serializers.DictField(
        child=_StrictString(max_length=MAX_SECRET_CHARS),
        write_only=True,
        required=False,
        help_text="For a provider whose key is HTTP Basic's user and password "
        "(credential.parts in the card): the value of each part by its header "
        "name, sent instead of value.",
    )

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(
                "credential needs value, or parts for a two-part key"
            )
        if "value" in attrs and "parts" in attrs:
            raise serializers.ValidationError("send value or parts, not both")
        return attrs


class ConnectorAddRequestSerializer(serializers.Serializer):
    """The org comes from the session. ``provider`` defaults to the app's
    default provider, ``mode`` to agent (one shared account). ``credential``
    is required for a provider whose credential mode is shared, and refused
    for one that needs none."""

    provider = _StrictString(max_length=64, required=False)
    mode = serializers.ChoiceField(
        choices=catalog.ACCOUNT_MODES, required=False, default=catalog.AGENT
    )
    url_variables = serializers.DictField(
        child=_StrictString(), required=False, default=dict
    )
    part_values = serializers.DictField(
        child=_StrictString(),
        required=False,
        default=dict,
        help_text="The value of each customer-set key part the provider declares "
        "(credential.customer_parts), by the part's name: 1-253 printable ASCII "
        "characters, no space. Stored as plain org server config, never in the "
        "vault; never echoed in a log or an error.",
    )
    credential = _CredentialValueSerializer(required=False)


class ConnectorReplaceRequestSerializer(serializers.Serializer):
    """The new key of an added connector (``value``, or ``parts`` for a
    two-part key) and, for a provider with customer-set parts, every one of
    them with its value (the stored ones when left out)."""

    part_values = serializers.DictField(
        child=_StrictString(), required=False, default=dict
    )
    credential = _CredentialValueSerializer()


class ConnectorPartValuesRequestSerializer(serializers.Serializer):
    """Every customer-set part of the provider, with its value."""

    part_values = serializers.DictField(child=_StrictString())


# --- Response contracts ---------------------------------------------------------


class _VendorSerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True)
    domains = serializers.ListField(child=serializers.CharField())


class _IconSourceSerializer(serializers.Serializer):
    url = serializers.CharField()
    license = serializers.CharField()
    version = serializers.CharField()
    fetched_at = serializers.CharField()


class _IconSerializer(serializers.Serializer):
    """The app's mark as inline SVG markup (the embed's CSP allows no data: URI
    and no external image): plain shapes only, checked at load."""

    light = serializers.CharField()
    dark = serializers.CharField()
    color = serializers.CharField(allow_null=True)
    source = _IconSourceSerializer()  # type: ignore[assignment]


class _ToolSerializer(serializers.Serializer):
    name = serializers.CharField()
    title = serializers.CharField(allow_blank=True)
    description = serializers.CharField(allow_blank=True)
    read_only = serializers.BooleanField()  # type: ignore[assignment]
    destructive = serializers.BooleanField()
    idempotent = serializers.BooleanField()
    open_world = serializers.BooleanField()
    gateway_posture = serializers.ChoiceField(choices=[catalog.ALLOW, catalog.DENY])
    reason = serializers.CharField(allow_null=True)


class _URLVariableSerializer(serializers.Serializer):
    name = serializers.CharField()
    description = serializers.CharField()
    pattern = serializers.CharField()
    default = serializers.CharField(allow_null=True)


class _CustomerPartSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="The key of the part in part_values.")
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]
    help = serializers.CharField(allow_blank=True)
    help_url = serializers.CharField(allow_blank=True)
    kind = serializers.ChoiceField(
        choices=["host_selector"],
        required=False,
        help_text="host_selector: the value is the customer's own host, held to "
        "the vendor's domains; changing it detaches the stored key.",
    )
    hosts = serializers.ListField(child=serializers.CharField(), required=False)
    ports = serializers.ListField(child=serializers.IntegerField(), required=False)
    host_match = serializers.ChoiceField(
        choices=["exact", "subdomain"],
        required=False,
        help_text="How the host is named: exact is one of hosts as written, "
        "subdomain is the customer's own host under one of them. Absent, it is "
        "either.",
    )
    placeholder = serializers.CharField(
        required=False, help_text="An example of the value, for its empty field."
    )

    def get_fields(self):
        fields = super().get_fields()
        fields["in"] = serializers.ChoiceField(
            choices=["header", "query", "url_variable"],
            help_text="Where the value goes: header, query or url_variable.",
        )
        return fields


class _SecretPartSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="The header the part is sent in.")
    role = serializers.ChoiceField(choices=["user", "password"])
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]
    help = serializers.CharField(allow_blank=True)
    help_url = serializers.CharField(allow_blank=True)


class _CredentialSerializer(serializers.Serializer):
    """What the server's credential is, and what an admin stores in the vault
    for it (kind, header_name, in and name, as POST /agentcc/mcp/credentials/
    takes them). Never a value."""

    mode = serializers.ChoiceField(choices=["none", "shared", "per_user"])
    kind = serializers.CharField(allow_null=True)
    header_name = serializers.CharField(allow_blank=True)
    name = serializers.CharField(
        allow_blank=True,
        help_text="The header (Authorization for a bearer), query parameter or "
        "URL variable the key goes in; empty with no credential.",
    )
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]
    help = serializers.CharField(allow_blank=True)
    help_url = serializers.CharField(allow_blank=True)
    managed_by_platform = serializers.BooleanField(required=False)
    managed_ready = serializers.BooleanField(required=False)
    managed_by = serializers.CharField(required=False, allow_blank=True)
    billing_model = serializers.CharField(required=False, allow_blank=True)
    requires_user_key = serializers.BooleanField(required=False)
    parts = _SecretPartSerializer(
        many=True,
        required=False,
        help_text="The two secret parts of a key that is HTTP Basic's user and "
        "password, each sent in its own header; an add takes them as "
        "credential.parts. Present only for a provider that has them.",
    )
    customer_parts = _CustomerPartSerializer(
        many=True,
        required=False,
        help_text="The key parts each customer sets, which an add takes as "
        "part_values; present only for a provider that has some.",
    )

    def get_fields(self):
        # ``in`` is a Python keyword, so it is declared here.
        fields = super().get_fields()
        fields["in"] = serializers.ChoiceField(
            choices=["", "header", "query", "url_variable"],
            allow_blank=True,
            help_text="Where the key goes: header, query or url_variable; empty "
            "with no credential.",
        )
        return fields


class _AddedCredentialSerializer(_CredentialSerializer):
    connected = serializers.BooleanField()


class _OwnOAuthAppSerializer(serializers.Serializer):
    client_group = serializers.CharField()
    redirect_uri = serializers.CharField(allow_blank=True)
    required = serializers.BooleanField()  # type: ignore[assignment]


class _ProviderConnectSerializer(serializers.Serializer):
    """How a per-person provider connects. A pilot connector's sign-in carries
    ``state``, ``reason`` and ``own_app``; a discovered MCP OAuth provider
    carries ``configure_oauth``. ``served`` is always present."""

    served = serializers.BooleanField()
    state = serializers.ChoiceField(
        choices=["ready", "registration_required", "unavailable"], required=False
    )
    reason = serializers.CharField(allow_blank=True, required=False)
    own_app = _OwnOAuthAppSerializer(required=False)
    configure_oauth = serializers.BooleanField(required=False)
    one_click_ready = serializers.BooleanField(required=False)


class _ProviderSerializer(serializers.Serializer):
    id = serializers.CharField()
    version = serializers.CharField()
    catalog_ref = serializers.CharField()
    kind = serializers.CharField()
    publisher = serializers.CharField()
    vendor_status = serializers.CharField()
    tier = serializers.CharField()
    lifecycle = serializers.CharField()
    account_modes = serializers.ListField(child=serializers.CharField())
    transport = serializers.CharField()
    era = serializers.CharField()
    url_template = serializers.CharField()
    url_variables = _URLVariableSerializer(many=True)
    credential = _CredentialSerializer()
    tools = _ToolSerializer(many=True)
    connect = _ProviderConnectSerializer(required=False)
    managed_ready = serializers.BooleanField(required=False)


class _VirtualServerRefSerializer(serializers.Serializer):
    slug = serializers.CharField()
    id = serializers.CharField(allow_null=True)


class _BaselineSerializer(serializers.Serializer):
    """The provider's first listing, taken at add: what the virtual server
    composes is what was allowed then."""

    tool_count = serializers.IntegerField(min_value=0)
    tools_hash = serializers.RegexField(
        r"^[0-9a-f]{64}$",
        help_text="The gateway's hash of the listing (mcp-probe-v1 tools_hash).",
    )


class _ServerStartSerializer(serializers.Serializer):
    state = serializers.ChoiceField(choices=["unavailable"])
    reason = serializers.ChoiceField(choices=["microsoft_coming_soon"])


class _ServerToolSerializer(serializers.Serializer):
    """A tool the server's own virtual server composes, excludes or denies,
    with the access it stores: allowed, approval_required (runs once an Owner
    or Admin approves the call), denied (by an access rule) or excluded (not
    served)."""

    name = serializers.CharField()
    access = serializers.ChoiceField(choices=catalog.TOOL_ACCESS)


class _ServerSerializer(serializers.Serializer):
    """``tools`` is present when the server has its own virtual server that
    the card can read exactly, so each tool's stored access can be named."""

    server_id = serializers.CharField()
    catalog_ref = serializers.CharField()
    provider = serializers.CharField()
    version = serializers.CharField()
    credential_mode = serializers.CharField()
    enabled = serializers.BooleanField()
    connected = serializers.BooleanField()
    virtual_server = _VirtualServerRefSerializer(allow_null=True)
    start_url = serializers.CharField(required=False, allow_null=True)
    start = _ServerStartSerializer(required=False)
    tools = _ServerToolSerializer(many=True, required=False)
    part_values = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text="The customer-set parts the server was added with (plain "
        "config, never a secret); present only when it has some.",
    )
    connected_by = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Who stored the server's shared key: their name, else "
        "their email; null when that person is gone.",
    )
    connected_at = serializers.CharField(
        required=False, help_text="When the server's shared key was stored."
    )
    key_hint = serializers.CharField(
        required=False,
        min_length=4,
        max_length=4,
        help_text="The last four characters of the stored key, never more; "
        "present only for a key of twelve characters or more.",
    )


class ConnectorAppSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField()
    vendor = _VendorSerializer()
    ee_category = serializers.CharField()
    group = serializers.CharField()
    categories = serializers.ListField(child=serializers.CharField())
    tags = serializers.ListField(child=serializers.CharField())
    docs_url = serializers.CharField()
    icon = _IconSerializer(allow_null=True)
    lifecycle = serializers.CharField()
    status = serializers.ChoiceField(choices=("coming_soon",), required=False)
    unavailable_reason = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Machine-readable reason why the connector is not currently connectable (e.g. endpoint_unreachable).",
    )
    default_provider = serializers.CharField(allow_null=True)
    auth_kind = serializers.ChoiceField(
        choices=catalog.AUTH_KINDS,
        allow_null=True,
        help_text="How the default provider signs in: api_key, oauth_dcr (the "
        "vendor registers a client itself), oauth_client_needed (a "
        "pre-registered client) or none; null for a shape with no word here.",
    )
    auth_modes = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Ordered list of auth modes available across the app's providers "
        "(e.g. ['managed_vendor', 'api_key'] or ['oauth2', 'api_key']).",
    )
    default_auth_mode = serializers.CharField(
        allow_null=True,
        required=False,
        help_text="Canonical auth mode of the app's default provider.",
    )
    supports_platform_oauth = serializers.BooleanField(
        required=False,
        help_text="True when 1-click Future AGI Platform OAuth or DCR/CIMD is configured and ready.",
    )
    supports_one_click_oauth = serializers.BooleanField(
        required=False,
        help_text="True when 1-click OAuth sign-in is actually configured and reachable on this deployment.",
    )
    supports_managed_instant = serializers.BooleanField(
        required=False,
        help_text="True when Future AGI Managed Vendor (zero-key instant enable) is supported.",
    )
    supports_custom_oauth = serializers.BooleanField(
        required=False,
        help_text="True when bringing an organization's own OAuth app is supported.",
    )
    supports_api_key = serializers.BooleanField(
        required=False,
        help_text="True when bringing an API key / PAT / Basic credential is supported.",
    )
    availability = serializers.ChoiceField(
        choices=catalog.AVAILABILITY,
        help_text="This org's view: connected, available, needs_setup (the "
        "default provider's sign-in says a client or registration is required) "
        "or coming_soon.",
    )
    providers = _ProviderSerializer(many=True)
    connected = serializers.BooleanField()
    servers = _ServerSerializer(many=True)
    disconnected = serializers.BooleanField(
        required=False,
        help_text="True for an app the org has no server of now whose stored "
        "key was deleted by a disconnect; absent otherwise.",
    )


class ConnectorAddResultSerializer(serializers.Serializer):
    app = serializers.CharField()
    provider = serializers.CharField()
    catalog_ref = serializers.CharField()
    server_id = serializers.CharField()
    mode = serializers.CharField()
    url = serializers.CharField()
    url_variables = serializers.DictField(child=serializers.CharField())
    part_values = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text="The customer-set part values stored, present only for a "
        "provider that has such parts.",
    )
    credential = _AddedCredentialSerializer()
    virtual_server = _VirtualServerRefSerializer()
    tools = _ToolSerializer(
        many=True, help_text="The tools the provider listed at add, with posture."
    )
    baseline = _BaselineSerializer(required=False)
    start_url = serializers.CharField(required=False, allow_null=True)
    mcp_enabled = serializers.BooleanField()
    mcp_turned_on = serializers.BooleanField()
    version = serializers.IntegerField()
    auth_mode = serializers.CharField(required=False)
    managed_by_platform = serializers.BooleanField(required=False)
    billing_model = serializers.CharField(required=False, allow_blank=True)
    platform_key_source = serializers.CharField(required=False, allow_null=True)
    gateway_synced = serializers.BooleanField()
    gateway_warning = serializers.CharField(required=False)


class ConnectorAddResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorAddResultSerializer()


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


class ConnectorReplaceResultSerializer(serializers.Serializer):
    app = serializers.CharField()
    provider = serializers.CharField()
    catalog_ref = serializers.CharField()
    server_id = serializers.CharField()
    part_values = serializers.DictField(child=serializers.CharField(), required=False)
    credential = _AddedCredentialSerializer()
    version = serializers.IntegerField()
    gateway_synced = serializers.BooleanField()
    gateway_warning = serializers.CharField(required=False)


class ConnectorReplaceResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorReplaceResultSerializer()


class ConnectorRemoveResultSerializer(serializers.Serializer):
    app = serializers.CharField()
    removed_servers = serializers.ListField(child=serializers.CharField())
    removed_virtual_servers = serializers.ListField(child=serializers.CharField())
    revoked_credentials = serializers.ListField(child=serializers.UUIDField())
    version = serializers.IntegerField()
    gateway_synced = serializers.BooleanField()
    gateway_warning = serializers.CharField(required=False)


class ConnectorRemoveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorRemoveResultSerializer()


# --- Views -------------------------------------------------------------------


class _CatalogView(APIView):
    """Reads need a login in the org; writes an org gateway admin."""

    permission_classes = [IsAuthenticated]
    write_methods = frozenset({"POST", "DELETE"})
    _gm = GeneralMethods()

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.request.method in self.write_methods:
            permissions.append(IsOrgGatewayAdmin())  # type: ignore[attr-defined]
        return permissions

    def _refused(self, error):
        if isinstance(error, OrgConfigRejected):
            return with_rejection_param(self._gm.bad_request(error), error)
        status = next(code for kind, code in _STATUS if isinstance(error, kind))
        return with_rejection_param(
            self._gm.custom_error_response(status, str(error), code=error.code),
            error,
        )

    def _no_org(self):
        return self._gm.bad_request("Organization context is required")

    def _written(self, result, status=None):
        if not result["gateway_synced"]:
            result.setdefault("gateway_warning", GATEWAY_SYNC_FAILED_MESSAGE)
        if status is None:
            return self._gm.success_response(result)
        return self._gm.success_response(result, status=status)


class ConnectorAddView(_CatalogView):
    write_methods = frozenset({"POST", "PUT", "DELETE"})

    def get_throttles(self):
        # An add or a replacement calls the gateway's probe, so it also spends
        # the probe's budget (10 a minute per org, shared with Test connection).
        throttles = super().get_throttles()
        if self.request.method in ("POST", "PUT"):
            throttles.append(MCPProbeOrgThrottle())
        return throttles

    @validated_request(
        request_serializer=ConnectorAddRequestSerializer,
        responses={201: ConnectorAddResponseSerializer, **_ERRORS},
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request, app_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._no_org()
        data = request.validated_data
        credential = data.get("credential")
        try:
            result = catalog.add_connector(
                org,
                app_id,
                provider_id=data.get("provider"),
                mode=data["mode"],
                url_variables=data["url_variables"],
                actor=request.user,
                credential=credential.get("value") if credential else None,
                credential_parts=credential.get("parts") if credential else None,
                part_values=data["part_values"],
            )
        except (catalog.ConnectorCatalogError, OrgConfigRejected) as e:
            return self._refused(e)
        return self._written(result, status=HTTP_201_CREATED)

    @validated_request(
        request_serializer=ConnectorReplaceRequestSerializer,
        responses={200: ConnectorReplaceResponseSerializer, **_ERRORS},
        request_methods=["PUT"],
        reject_unknown_fields=True,
    )
    def put(self, request, app_id):
        """Replace the added app's key (and its region or host) on the same
        server, after the add's key check with the new values."""
        org = getattr(request, "organization", None)
        if org is None:
            return self._no_org()
        data = request.validated_data
        credential = data["credential"]
        try:
            result = catalog.replace_credentials(
                org,
                app_id,
                actor=request.user,
                credential=credential.get("value"),
                credential_parts=credential.get("parts"),
                part_values=data["part_values"],
            )
        except (catalog.ConnectorCatalogError, OrgConfigRejected) as e:
            return self._refused(e)
        return self._written(result)

    @validated_request(responses={200: ConnectorRemoveResponseSerializer, **_ERRORS})
    def delete(self, request, app_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._no_org()
        try:
            result = catalog.remove_connector(org, app_id, actor=request.user)
        except (catalog.ConnectorCatalogError, OrgConfigRejected) as e:
            return self._refused(e)
        return self._written(result)


class ConnectorPartValuesView(_CatalogView):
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
        responses={200: ConnectorPartValuesResponseSerializer, **_ERRORS},
        request_methods=["PUT"],
        reject_unknown_fields=True,
    )
    def put(self, request, app_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._no_org()
        try:
            result = catalog.edit_part_values(
                org,
                app_id,
                part_values=request.validated_data["part_values"],
                actor=request.user,
            )
        except (catalog.ConnectorCatalogError, OrgConfigRejected) as e:
            return self._refused(e)
        return self._written(result)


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


class ConnectorConnectionScopeView(_CatalogView):
    """PATCH ``/agentcc/connectors/apps/<app_id>/connection/`` — switch a
    connected app between Personal (``per_user``) and Workspace (``shared``) scope.
    """

    write_methods = frozenset({"PATCH"})

    @validated_request(
        request_serializer=ConnectorConnectionScopeRequestSerializer,
        responses={200: ConnectorConnectionScopeResponseSerializer, **_ERRORS},
        request_methods=["PATCH"],
        reject_unknown_fields=True,
    )
    def patch(self, request, app_id):
        org = getattr(request, "organization", None)
        if org is None:
            return self._no_org()
        try:
            result = catalog.update_connection_scope(
                org,
                app_id,
                connection_scope=request.validated_data["connection_scope"],
                actor=request.user,
            )
        except (catalog.ConnectorCatalogError, OrgConfigRejected) as e:
            return self._refused(e)
        return self._written(result)


class ConnectorToolRouterQuerySerializer(serializers.Serializer):
    q = serializers.CharField(max_length=256, required=True)
    top_k = serializers.IntegerField(
        min_value=1, max_value=50, required=False, default=8
    )
    vertical = serializers.RegexField(r"^[a-z_]{1,32}$", required=False)
    read_only = serializers.ChoiceField(choices=["true", "false"], required=False)  # type: ignore[assignment]


class ConnectorToolRouterView(_CatalogView):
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
        result = tool_router.get_connector_tool_router().route(
            params["q"],
            top_k=params.get("top_k", 8),
            vertical=params.get("vertical"),
            read_only_only=params.get("read_only") == "true",
        )
        return self._gm.success_response(result)


class ConnectorParitySummaryView(_CatalogView):
    """Return catalog scale and category breakdown across all enterprise connectors."""

    def get(self, request):
        return self._gm.success_response(
            tool_router.get_connector_tool_router().parity_summary()
        )


class ConnectorVirtualBundleRequestSerializer(serializers.Serializer):
    slug = serializers.RegexField(r"^[a-z0-9][a-z0-9_-]{1,47}$")
    title = serializers.CharField(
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
        choices=["search", "direct", "router"], default="search"
    )
    require_approval_for_write = serializers.BooleanField(default=True)


class ConnectorVirtualBundleResultSerializer(serializers.Serializer):
    slug = serializers.CharField()
    virtual_server_id = serializers.CharField(allow_null=True, required=False)
    endpoint_path = serializers.CharField()
    title = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    members = serializers.ListField(child=serializers.CharField())
    mode = serializers.CharField()
    require_approval_for_write = serializers.BooleanField()
    approval = serializers.DictField(required=False)
    version = serializers.IntegerField()
    gateway_synced = serializers.BooleanField()
    gateway_warning = serializers.CharField(required=False)


class ConnectorVirtualBundleResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorVirtualBundleResultSerializer()


class ConnectorVirtualBundleView(_CatalogView):
    """GET/POST ``/agentcc/connectors/virtual-bundles/`` — list or persist
    multi-connector Virtual MCP bundles at ``/mcp/v/<slug>`` with enforced
    member lists and write-approval policy.
    """

    write_methods = frozenset({"POST"})

    def get(self, request):
        org = getattr(request, "organization", None)
        if org is None:
            return self._no_org()
        return self._gm.success_response({"bundles": catalog.list_virtual_bundles(org)})

    @validated_request(
        request_serializer=ConnectorVirtualBundleRequestSerializer,
        responses={200: ConnectorVirtualBundleResponseSerializer, **_ERRORS},
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request):
        org = getattr(request, "organization", None)
        if org is None:
            return self._no_org()
        data = request.validated_data
        try:
            result = catalog.save_virtual_bundle(
                org,
                slug=data["slug"],
                title=data.get("title", ""),
                description=data.get("description", ""),
                connectors=data["connectors"],
                mode=data.get("mode", "search"),
                require_approval_for_write=data.get("require_approval_for_write", True),
                actor=request.user,
            )
        except (catalog.ConnectorCatalogError, OrgConfigRejected) as e:
            return self._refused(e)
        return self._written(result)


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
_CACHED_KEY: tuple[str, int, int] | None = None
_CACHED_BUNDLE: dict[str, Any] | None = None


def _load_env_catalog_bundle() -> dict:
    override = (os.environ.get("AGENTCC_CONNECTOR_CATALOG_PATH") or "").strip()
    path = Path(override)
    try:
        raw = _read_bundle_json(path)
    except (OSError, ValueError, TypeError):
        return {"version": "", "sha256": "", "source_commit": "", "apps": []}
    from agentcc.services.connector_catalog_filter import filter_app_providers

    providers_by_app: dict[str, list[dict]] = {}
    for provider in raw.get("providers") or []:
        if not isinstance(provider, dict):
            continue
        app_id = provider.get("app")
        if isinstance(app_id, str) and app_id:
            providers_by_app.setdefault(app_id, []).append(provider)
    apps: list[dict] = []
    for app in raw.get("apps") or []:
        if not isinstance(app, dict):
            continue
        app_id = app.get("id")
        if not isinstance(app_id, str) or not app_id:
            continue
        providers = list(app.get("providers") or providers_by_app.get(app_id, []))
        apps.append(filter_app_providers({**app, "id": app_id, "providers": providers}))
    return {
        "version": str(raw.get("version") or ""),
        "sha256": str(raw.get("sha256") or ""),
        "source_commit": str(raw.get("sourceCommit") or raw.get("source_commit") or ""),
        "apps": apps,
    }


def _env_catalog_list_response(request, org):
    from rest_framework.response import Response

    from agentcc.services.connector_catalog_filter import search_and_paginate_catalog

    bundle = _load_env_catalog_bundle()
    connected_ids = _connected_app_ids(org)
    apps = [{**app, "connected": app["id"] in connected_ids} for app in bundle["apps"]]
    query = request.validated_query_data
    kind_filter = query.get("kind")
    if kind_filter:
        apps = [
            app
            for app in apps
            if any(
                isinstance(prov, dict) and prov.get("kind") == kind_filter
                for prov in (app.get("providers") or [])
            )
        ]
    tier_filter = (query.get("tier") or "").strip().lower()
    if tier_filter:
        apps = [
            app
            for app in apps
            if str(app.get("tier") or "").strip().lower() == tier_filter
            or any(
                isinstance(prov, dict)
                and str(
                    prov.get("tier") or (prov.get("quality") or {}).get("tier") or ""
                )
                .strip()
                .lower()
                == tier_filter
                for prov in (app.get("providers") or [])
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
    )
    return Response(
        {
            "count": paged["count"],
            "next": str(paged["next"]) if paged["next"] is not None else None,
            "previous": str(paged["previous"])
            if paged["previous"] is not None
            else None,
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


def _env_catalog_app_response(gm, org, app_id):
    bundle = _load_env_catalog_bundle()
    connected_ids = _connected_app_ids(org)
    for app in bundle["apps"]:
        if app.get("id") == app_id:
            return gm.success_response({**app, "connected": app_id in connected_ids})
    return gm.custom_error_response(404, f"Connector app '{app_id}' not found")
