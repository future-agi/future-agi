"""
URL configuration for tfc project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

import json
import threading
from functools import wraps

from django.apps import apps
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.core.cache import caches
from django.http import HttpResponse
from django.urls import include, path, re_path
from django.utils.cache import add_never_cache_headers
from django.views.generic import RedirectView
from django.views.static import serve
from drf_yasg import openapi
from drf_yasg.views import get_schema_view
from rest_framework.permissions import AllowAny

from accounts.views.audit_logs import AuditLogListView
from tfc.admin_site import install_default_site
from tfc.capabilities.views import CapabilitiesView
from tfc.ee_loader import has_ee
from tfc.utils.api_root_access import install_api_root_access
from tfc.utils.api_schema_access import APISchemaAccess
from tfc.views.deployment import DeploymentInfoView
from tfc.views.health import (
    AuthenticatedHealthView,
    AuthStackHealthView,
    HealthCheckView,
    LangfuseCompatProjectsView,
    LangfuseCompatTracesView,
)
from tfc.views.host_update_status import HostUpdateStatusView
from tfc.views.metrics import backend_metrics
from tfc.views.setup_checks import SetupChecksView
from tfc.views.socket import CallWebsocketView
from tracer.views.clickhouse_health import ClickHouseHealthView
from tracer.views.langfuse_ingestion import LangfuseIngestionView
from tracer.views.otlp import OTLPHealthView
from tracer.views.span_attributes import (
    SpanAttributeDetailView,
    SpanAttributeKeysView,
    SpanAttributeValuesView,
)

info_api = openapi.Info(
    title="Future AGI Management API",
    default_version="v1",
    description="The endpoints defined below allow users to programmatically carry out various actions on the Future AGI platform.",
    terms_of_service="https://futureagi.com/legal",
    contact=openapi.Contact(email="help@futureagi.com"),
    license=openapi.License(
        name="Apache 2.0", url="http://www.apache.org/licenses/LICENSE-2.0.html"
    ),
)
schema_view = get_schema_view(
    info_api, public=True, permission_classes=[APISchemaAccess]
)
_schema_build_lock = threading.Lock()
_SCHEMA_CACHE_TIMEOUT_SECONDS = 24 * 60 * 60
# Stand-ins written into cached bytes once at build time so warm hits swap only
# the validated host and scheme without reparsing multi-MB schema payloads.
_HOST_MARK = "schema-host-mark.invalid"
_SCHEME_MARK = "schema-scheme-mark"
_QUOTED_HOST_MARK_BYTES = b'"schema-host-mark.invalid"'
_QUOTED_SCHEME_MARK_BYTES = b'"schema-scheme-mark"'
_YAML_SCHEMA_MEDIA_TYPES = frozenset(
    {"application/yaml", "application/x-yaml", "text/yaml"}
)


def _yaml_quote_scalar(value: str) -> str:
    """Encode ``value`` as a YAML double-quoted scalar."""
    return json.dumps(value)


def _is_json_schema_media_type(media_type: str) -> bool:
    return media_type == "application/json" or media_type.endswith("+json")


def _is_yaml_schema_media_type(media_type: str) -> bool:
    return media_type in _YAML_SCHEMA_MEDIA_TYPES or media_type.endswith("+yaml")


def _is_rewritable_schema_media_type(media_type: str) -> bool:
    if _is_json_schema_media_type(media_type):
        return True
    return _is_yaml_schema_media_type(media_type)


def _yaml_top_level_key(line: str) -> str | None:
    if not line or line[0] in (" ", "\t", "#", "-"):
        return None
    key, sep, _ = line.partition(":")
    if not sep:
        return None
    stripped = key.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ("'", '"'):
        stripped = stripped[1:-1]
    return stripped


def _rewrite_json_schema_origin(content: bytes, *, scheme: str, host: str) -> bytes:
    """Return OpenAPI JSON bytes with per-request ``host`` and ``schemes``."""
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return content
    if not isinstance(payload, dict):
        return content
    if host:
        payload["host"] = host
    else:
        payload.pop("host", None)
    payload["schemes"] = [scheme]
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _rewrite_yaml_schema_origin(content: bytes, *, scheme: str, host: str) -> bytes:
    """Return OpenAPI YAML bytes with per-request ``host`` and ``schemes``."""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return content

    lines = text.splitlines(keepends=True)
    if not lines:
        return content

    newline = "\r\n" if "\r\n" in text else "\n"
    host_line = f"host: {_yaml_quote_scalar(host)}{newline}" if host else ""
    schemes_block = f"schemes:{newline}- {_yaml_quote_scalar(scheme)}{newline}"

    out: list[str] = []
    skipping: str | None = None
    wrote_host = not host
    wrote_schemes = False

    for line in lines:
        if skipping is not None:
            stripped = line.lstrip(" \t")
            is_indented = len(stripped) < len(line)
            is_blank = stripped in ("", "\n", "\r\n")
            is_seq_item = skipping == "schemes" and (
                line.startswith("- ") or line in ("-\n", "-\r\n", "-")
            )
            if is_indented or is_seq_item or is_blank:
                continue
            skipping = None

        top_key = _yaml_top_level_key(line)
        if top_key == "host":
            skipping = "host"
            if host_line and not wrote_host:
                out.append(host_line)
                wrote_host = True
            continue
        if top_key == "schemes":
            skipping = "schemes"
            if not wrote_schemes:
                out.append(schemes_block)
                wrote_schemes = True
            continue
        out.append(line)

    if not wrote_host or not wrote_schemes:
        missing: list[str] = []
        if host_line and not wrote_host:
            missing.append(host_line)
        if not wrote_schemes:
            missing.append(schemes_block)
        insert_at = 1 if out and out[0].strip() == "---" else 0
        out[insert_at:insert_at] = missing

    return "".join(out).encode("utf-8")


def _rewrite_schema_origin(
    content: bytes,
    *,
    media_type: str,
    scheme: str,
    host: str,
) -> bytes:
    """Apply per-request ``host`` and ``schemes`` without mutating cached bytes."""
    if _is_json_schema_media_type(media_type):
        return _rewrite_json_schema_origin(content, scheme=scheme, host=host)
    if _is_yaml_schema_media_type(media_type):
        return _rewrite_yaml_schema_origin(content, scheme=scheme, host=host)
    return content


def _apply_cached_schema_origin(
    entry: dict,
    *,
    media_type: str,
    scheme: str,
    host: str,
) -> bytes:
    """Swap pre-templated origin markers or fall back to full rewrite."""
    raw: bytes = entry["content"]
    if (
        entry.get("origin_templated")
        and host
        and _HOST_MARK not in scheme
        and _QUOTED_HOST_MARK_BYTES in raw
        and _QUOTED_SCHEME_MARK_BYTES in raw
    ):
        if _is_json_schema_media_type(media_type):
            host_bytes = json.dumps(host, ensure_ascii=False).encode("utf-8")
            scheme_bytes = json.dumps(scheme, ensure_ascii=False).encode("utf-8")
            body = raw.replace(_QUOTED_SCHEME_MARK_BYTES, scheme_bytes, 1)
            return body.replace(_QUOTED_HOST_MARK_BYTES, host_bytes, 1)
        if _is_yaml_schema_media_type(media_type):
            host_bytes = _yaml_quote_scalar(host).encode("utf-8")
            scheme_bytes = _yaml_quote_scalar(scheme).encode("utf-8")
            body = raw.replace(_QUOTED_SCHEME_MARK_BYTES, scheme_bytes, 1)
            return body.replace(_QUOTED_HOST_MARK_BYTES, host_bytes, 1)
    return _rewrite_schema_origin(raw, media_type=media_type, scheme=scheme, host=host)


def _cache_public_schema(view_factory, *args):
    view = view_factory(*args)
    # Internal-only view used after access control (never mounted directly):
    # skips re-authenticating and re-checking APISchemaAccess once serve_schema
    # has authorized the caller.
    internal_kwargs = {
        **view.initkwargs,
        "authentication_classes": (),
        "permission_classes": (AllowAny,),
    }
    public_view = view.cls.as_view(**internal_kwargs)
    cache_namespace = "docs" if args else "schema"

    def _apply_browser_cache_headers(resp, *, is_public):
        if is_public:
            add_never_cache_headers(resp)
        else:
            resp["Cache-Control"] = "private, no-store"
            resp["Pragma"] = "no-cache"
        return resp

    def _response_from_cached(entry, *, is_public, scheme, host, head=False):
        content_type = entry["content_type"]
        media_type = content_type.split(";", 1)[0].strip().lower()
        body = _apply_cached_schema_origin(
            entry,
            media_type=media_type,
            scheme=scheme,
            host=host,
        )
        resp = HttpResponse(
            b"" if head else body,
            content_type=content_type,
            status=entry.get("status", 200),
        )
        resp["Content-Length"] = str(len(body))
        return _apply_browser_cache_headers(resp, is_public=is_public)

    def _render_schema(request, *args, **kwargs):
        original_method = request.method
        if original_method == "HEAD":
            request.method = "GET"
        try:
            return public_view(request, *args, **kwargs)
        finally:
            request.method = original_method

    @wraps(view)
    def serve_schema(request, *args, **kwargs):
        # Public schemas ignore optional malformed credentials and share one
        # server-side cache entry per negotiated representation. Closed
        # deployments authenticate and authorize every caller before consulting
        # the cache or building the schema.
        is_public = getattr(settings, "API_SCHEMA_PUBLIC", False)
        negotiated = None
        if not is_public:
            auth_view = view.cls(**view.initkwargs)
            auth_view.setup(request, *args, **kwargs)
            drf_request = auth_view.initialize_request(request, *args, **kwargs)
            auth_view.request = drf_request
            auth_view.headers = auth_view.default_response_headers
            try:
                auth_view.initial(drf_request, *args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - mirror APIView.dispatch
                response = auth_view.handle_exception(exc)
                final = auth_view.finalize_response(
                    drf_request, response, *args, **kwargs
                )
                return _apply_browser_cache_headers(final, is_public=False)
            negotiated = (
                drf_request.accepted_renderer,
                drf_request.accepted_media_type,
            )

        # Only cache HTTP 200 GET and HEAD responses when the openapi cache is
        # defined. HEAD renders a full GET-equivalent response for the cache,
        # then returns the same headers with an empty body.
        is_head = request.method == "HEAD"
        if request.method not in ("GET", "HEAD") or "openapi" not in settings.CACHES:
            response = _render_schema(request, *args, **kwargs)
            if is_head:
                if hasattr(response, "render"):
                    response = response.render()
                content_length = len(response.content)
                response.content = b""
                response["Content-Length"] = str(content_length)
            return _apply_browser_cache_headers(response, is_public=is_public)

        if negotiated is None:
            neg_view = view.cls(**internal_kwargs)
            neg_view.setup(request, *args, **kwargs)
            neg_request = neg_view.initialize_request(request, *args, **kwargs)
            neg_view.request = neg_request
            neg_view.headers = neg_view.default_response_headers
            neg_view.format_kwarg = neg_view.get_format_suffix(**kwargs)
            try:
                negotiated = neg_view.perform_content_negotiation(neg_request)
            except Exception as exc:  # noqa: BLE001 - mirror APIView.dispatch
                response = neg_view.handle_exception(exc)
                final = neg_view.finalize_response(
                    neg_request, response, *args, **kwargs
                )
                return _apply_browser_cache_headers(final, is_public=is_public)

        renderer, raw_media_type = negotiated
        media_type = raw_media_type.split(";", 1)[0].strip().lower()
        renderer_format = str(getattr(renderer, "format", "") or "").strip().lower()
        scheme = str(request.scheme or "http").strip().lower() or "http"
        host = request.get_host().strip()
        cache_key = f"openapi-schema:{cache_namespace}:{renderer_format}:{media_type}"

        cache = caches["openapi"]
        cached_entry = cache.get(cache_key)
        if cached_entry is not None:
            return _response_from_cached(
                cached_entry,
                is_public=is_public,
                scheme=scheme,
                host=host,
                head=is_head,
            )

        with _schema_build_lock:
            cached_entry = cache.get(cache_key)
            if cached_entry is not None:
                return _response_from_cached(
                    cached_entry,
                    is_public=is_public,
                    scheme=scheme,
                    host=host,
                    head=is_head,
                )
            response = _render_schema(request, *args, **kwargs)
            if hasattr(response, "render"):
                response = response.render()
            if response.status_code != 200:
                return _apply_browser_cache_headers(response, is_public=is_public)
            actual_content_type = response.get("Content-Type", "")
            actual_media_type = actual_content_type.split(";", 1)[0].strip().lower()
            raw_bytes = bytes(response.content)
            if _is_rewritable_schema_media_type(actual_media_type):
                templated = _rewrite_schema_origin(
                    raw_bytes,
                    media_type=actual_media_type,
                    scheme=_SCHEME_MARK,
                    host=_HOST_MARK,
                )
                origin_templated = (
                    templated.count(_QUOTED_HOST_MARK_BYTES) == 1
                    and templated.count(_QUOTED_SCHEME_MARK_BYTES) == 1
                )
                cached_content = templated if origin_templated else raw_bytes
            else:
                cached_content = raw_bytes
                origin_templated = False
            entry = {
                "content": cached_content,
                "content_type": actual_content_type,
                "content_length": len(cached_content),
                "status": response.status_code,
                "origin_templated": origin_templated,
            }
            if actual_media_type == media_type:
                cache.set(cache_key, entry, _SCHEMA_CACHE_TIMEOUT_SECONDS)
            return _response_from_cached(
                entry,
                is_public=is_public,
                scheme=scheme,
                host=host,
                head=is_head,
            )

    return serve_schema


# TfcConfig.ready() has made admin.site a TfcAdminSite already; repeating it
# here (then a no-op) builds the admin URLs below from that site even if this
# module is imported before that ready() runs.
install_default_site()
install_api_root_access()

urlpatterns = [
    path("", RedirectView.as_view(url="/docs/", permanent=False), name="root"),
    # ===========================================
    # Standard OTLP Endpoints (OpenTelemetry Protocol)
    # https://opentelemetry.io/docs/specs/otlp/
    # ===========================================
    # Migrated to fi-collector service (June 2026)
    # re_path(r"^v1/traces/?$", OTLPTraceView.as_view(), name="otlp-traces"),
    path("v1/health", OTLPHealthView.as_view(), name="otlp-health"),
    # ===========================================
    # Application Routes
    # ===========================================
    # ADMIN_ENABLED=false leaves the admin unregistered: admin/ answers 404.
    *(
        [path("admin/", admin.site.urls)]
        if getattr(settings, "ADMIN_ENABLED", True)
        else []
    ),
    path("accounts/", include("accounts.urls")),
    path("api/audit-logs/", AuditLogListView.as_view(), name="audit-log-list"),
    path("model-hub/", include("model_hub.urls")),
    path("simulate/", include("simulate.urls")),
    path("agent-playground/", include("agent_playground.urls")),
    path("omega-hub/", include("omega_hub.urls")),
    path("omega-rollout/", include("omega_rollout.urls")),
    path("workspace-config/", include("workspace_config.urls")),
    re_path(
        r"^swagger(?P<format>\.json|\.yaml)$",
        _cache_public_schema(schema_view.without_ui),
        name="schema-json",
    ),
    path("docs/", _cache_public_schema(schema_view.with_ui, "swagger"), name="swagger"),
    path("sdk/", include("sdk.urls")),
    path("tracer/", include("tracer.urls")),
    # Langfuse SDK compat: the SDK defaults to /api/public/otel/v1/traces
    path("api/public/otel/", include("tracer.otel_compat_urls")),
    # Langfuse-compatible endpoints (used by Vapi for credential validation)
    path(
        "api/public/health", AuthenticatedHealthView.as_view(), name="api-public-health"
    ),
    path(
        "api/public/projects",
        LangfuseCompatProjectsView.as_view(),
        name="api-public-projects",
    ),
    path(
        "api/public/traces",
        LangfuseCompatTracesView.as_view(),
        name="api-public-traces",
    ),
    path(
        "api/public/ingestion",
        LangfuseIngestionView.as_view(),
        name="api-public-ingestion",
    ),
    path("integrations/", include("integrations.urls")),
    path("webhooks/", include("webhooks.urls")),
    path("agentcc/", include("agentcc.urls")),
    path("", include("agentcc.urls_mcp_wellknown")),
    path("", include("agentcc.urls_hosted_connect_public")),
    path("ai-tools/", include("ai_tools.urls")),
    path("mcp/", include("mcp_server.urls")),
    path("webhooks/ops/", include("webhooks.ops_urls")),
    path(
        "falcon-ai/",
        include(
            # Gate on the app registry, not the environment: env vars can be
            # mutated after settings load (e.g. a stray load_dotenv() during
            # app-ready), and re-deriving the mode here would let the URLconf
            # disagree with INSTALLED_APPS and import models of an
            # uninstalled app.
            "ee.falcon_ai.urls"
            if apps.is_installed("ee.falcon_ai")
            else "tfc.ee_stub_urls"
        ),
    ),
    path("saml2_auth/", include("saml2_auth.urls")),
    path("call-websocket/", CallWebsocketView.as_view(), name="call-websocket"),
    path("health/", HealthCheckView.as_view(), name="health-check"),
    path("health/auth/", AuthStackHealthView.as_view(), name="health-auth"),
    # Prometheus scrapes /metrics with no trailing slash. Closed unless
    # METRICS_AUTH_TOKEN is set; a plain view, so it is not in the API schema.
    re_path(r"^metrics/?$", backend_metrics, name="backend-metrics"),
    path(
        "api/health/clickhouse/",
        ClickHouseHealthView.as_view(),
        name="health-clickhouse",
    ),
    # Span attribute discovery APIs (ClickHouse)
    path(
        "api/traces/span-attribute-keys/",
        SpanAttributeKeysView.as_view(),
        name="span-attribute-keys",
    ),
    path(
        "api/traces/span-attribute-values/",
        SpanAttributeValuesView.as_view(),
        name="span-attribute-values",
    ),
    path(
        "api/traces/span-attribute-detail/",
        SpanAttributeDetailView.as_view(),
        name="span-attribute-detail",
    ),
    path(
        "api/host-update-status/",
        HostUpdateStatusView.as_view(),
        name="host-update-status",
    ),
    path(
        "api/deployment-info/",
        DeploymentInfoView.as_view(),
        name="deployment-info",
    ),
    path(
        "api/capabilities/",
        CapabilitiesView.as_view(),
        name="capabilities",
    ),
    path(
        "api/setup-checks/",
        SetupChecksView.as_view(),
        name="setup-checks",
    ),
]

if has_ee("ee.usage"):
    from tfc.deployment_telemetry.config import is_cloud_deployment

    if is_cloud_deployment():
        # Same registry-not-environment rule as the falcon-ai mount above:
        # the control-plane app is only registered when settings saw a cloud
        # deployment, so mounting must follow the registry.
        if apps.is_installed("ee.cloud.control_plane"):
            urlpatterns += [
                path("", include("ee.cloud.control_plane.urls")),
            ]

        try:
            if apps.is_installed("ee.cloud.control_plane"):
                urlpatterns += [
                    path("usage/", include("ee.cloud.urls")),
                    path(
                        "telemetry/",
                        include("ee.cloud.telemetry.urls"),
                    ),
                ]
            else:
                urlpatterns += [
                    path(
                        "telemetry/",
                        include("ee.usage.deployment_telemetry_urls"),
                    )
                ]
        except ImportError:
            import structlog

            structlog.get_logger(__name__).warning(
                "cloud_url_mount_skipped", exc_info=True
            )

    # After ee.cloud.urls: Django takes the first match, so on Cloud the cloud
    # views of custom-billing/, v2/sandbox-entitlement/ and ledger/v1/events/
    # win, and these open-app views still answer every route ee.cloud does not
    # serve (for example on an ee.cloud that predates those routes).
    urlpatterns += [path("usage/", include("ee.usage.urls"))]

urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)

# Debug toolbar (only when DEBUG=True and installed)
if settings.DEBUG and "debug_toolbar" in settings.INSTALLED_APPS:
    import debug_toolbar

    urlpatterns = [path("__debug__/", include(debug_toolbar.urls))] + urlpatterns

# Custom static file serving for staging/production when DEBUG=False
if not settings.DEBUG:
    # Add custom static file serving for staging/production
    urlpatterns += [
        re_path(
            r"^static/(?P<path>.*)$", serve, {"document_root": settings.STATIC_ROOT}
        ),
    ]
