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

from functools import wraps

from django.apps import apps
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.generic import RedirectView
from django.views.static import serve
from drf_yasg import openapi
from drf_yasg.views import get_schema_view

from agentcc.readiness import readiness
from agentcc.views.hosted_connect_client import (
    app_client_document,
    app_logo,
    app_mark,
)
from agentcc.views.mcp_connect import connect_callback
from tfc.capabilities.views import CapabilitiesView
from tfc.ee_loader import has_ee
from tfc.utils.api_schema_access import APISchemaAccess
from tfc.views.deployment import DeploymentInfoView
from tfc.views.health import (
    AuthenticatedHealthView,
    AuthStackHealthView,
    HealthCheckView,
    LangfuseCompatTracesView,
)
from tfc.views.host_update_status import HostUpdateStatusView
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
SWAGGER_URL = "http://localhost:8000"
schema_view = get_schema_view(
    info_api, public=True, url=SWAGGER_URL, permission_classes=[APISchemaAccess]
)


def _cache_public_schema(view_factory, *args):
    view = view_factory(*args)
    cached = view_factory(
        *args, cache_timeout=24 * 60 * 60, cache_kwargs={"cache": "openapi"}
    )

    @wraps(view)
    def serve_schema(request, *args, **kwargs):
        # A page-cache hit runs before DRF authentication. Requests supplying
        # credentials must still have them checked on every call.
        if "Authorization" in request.headers or "X-Api-Key" in request.headers:
            return view(request, *args, **kwargs)
        # Settings without the schema cache (e.g. tests) serve uncached.
        if "openapi" not in settings.CACHES:
            return view(request, *args, **kwargs)
        return cached(request, *args, **kwargs)

    return serve_schema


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
    path("admin/", admin.site.urls),
    path("accounts/", include("accounts.urls")),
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
    # An end user's hosted sign-in, as a vendor sees it: the neutral callback
    # (the same view as /agentcc/mcp/connect/callback/), the app's client
    # metadata document, its mark and its logo.
    path("connect/callback/", connect_callback, name="connect-callback"),
    path(
        "connect/clients/<str:signed>.json",
        app_client_document,
        name="connect-app-client",
    ),
    path("connect/app-mark/<str:signed>.svg", app_mark, name="connect-app-mark"),
    path("connect/app-logo/<str:signed>.png", app_logo, name="connect-app-logo"),
    # OAuth and MCP discovery documents must sit at /.well-known/.
    path("", include("agentcc.urls_mcp_wellknown")),
    path("ai-tools/", include("ai_tools.urls")),
    path("mcp/", include("mcp_server.urls")),
    # Webhooks operations, staff only (webhooks DESIGN.md section 13.2). Kept apart from the API's "webhooks/" line
    # so the two branches merge without a conflict; that include has no "ops/" route, so either order resolves.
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
    path("readyz/", readiness, name="hosted-readiness"),
    path("health/auth/", AuthStackHealthView.as_view(), name="health-auth"),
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
                # Mount billed ee.cloud.urls BEFORE ee.usage.urls so cloud
                # billing routes (including usage/v2/retention/*) are never
                # shadowed by self-hosted fallback views in ee.usage.urls.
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
