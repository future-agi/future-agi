"""OpenAPI schema host/scheme derivation and GET envelope parity tests."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
import yaml
from django.conf import settings
from django.core.cache import caches
from django.test import override_settings
from django.urls import path
from drf_yasg import openapi
from drf_yasg.generators import OpenAPISchemaGenerator
from rest_framework.routers import DefaultRouter

from agentcc.serializers.custom_property import (
    AgentccCustomPropertySchemaListResponseSerializer,
)
from agentcc.serializers.org_config import AgentccOrgConfigActiveResponseSerializer
from agentcc.serializers.provider_credential import (
    AgentccProviderCredentialListResponseSerializer,
)
from agentcc.serializers.shadow import AgentccShadowExperimentListResponseSerializer
from agentcc.serializers.webhook import (
    AgentccWebhookEventListResponseSerializer,
    AgentccWebhookListResponseSerializer,
)
from agentcc.views.custom_property import AgentccCustomPropertySchemaViewSet
from agentcc.views.org_config import AgentccOrgConfigViewSet
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet
from agentcc.views.shadow_experiments import AgentccShadowExperimentViewSet
from agentcc.views.webhook_outbound import (
    AgentccWebhookEventViewSet,
    AgentccWebhookViewSet,
)
from model_hub.serializers.prompt_base_template import (
    PromptBaseTemplateCategoriesResponseSerializer,
    PromptBaseTemplateListResponseSerializer,
)
from model_hub.views.prompt_base_template import PromptBaseTemplateViewSet
from tfc import urls as tfc_urls
from tracer.serializers.observability_provider import (
    ObservabilityProviderListResponseSerializer,
)
from tracer.views.observability_provider import ObservabilityProviderViewSet
from tracer.views.score_analytics import (
    ScoreAnalyticsView,
    ScoreOverviewView,
    ScoreWhereView,
    ScoreWrittenView,
)

SCHEMA_CACHES = {
    **settings.CACHES,
    "openapi": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "openapi-host-scheme-parity-test",
        "OPTIONS": {"MAX_ENTRIES": 12},
    },
}


def _build_schema(patterns):
    return OpenAPISchemaGenerator(
        info=openapi.Info(title="Schema parity", default_version="v1"),
        patterns=patterns,
    ).get_schema(public=True)


def _response_definition(schema, route_suffix):
    # drf_yasg moves the shared route prefix into basePath on focused schemas.
    base = (schema.get("basePath") or "/").rstrip("/")
    expected_suffix = f"/{route_suffix.lstrip('/')}"
    matches = [
        item["get"]
        for short, item in schema["paths"].items()
        if f"{base}/{short.lstrip('/')}".endswith(expected_suffix) and "get" in item
    ]
    assert len(matches) == 1, f"Expected one GET route for {route_suffix}"
    response_schema = matches[0]["responses"]["200"]["schema"]
    ref = response_schema.get("$ref")
    assert ref and ref.startswith("#/definitions/"), response_schema
    def_name = ref.rsplit("/", 1)[-1]
    return def_name, schema.definitions[def_name]


@override_settings(
    CACHES={k: v for k, v in settings.CACHES.items() if k != "openapi"},
    API_SCHEMA_PUBLIC=True,
    ALLOWED_HOSTS=["*"],
)
def test_live_schema_derives_host_and_scheme_from_request(client):
    """GET /swagger.json reflects request host and scheme rather than localhost."""
    assert not hasattr(tfc_urls, "SWAGGER_URL")

    with patch.object(OpenAPISchemaGenerator, "get_endpoints", return_value={}):
        http_response = client.get("/swagger.json", HTTP_HOST="ai.example.com")
        https_response = client.get(
            "/swagger.json", HTTP_HOST="ai.example.com", secure=True
        )

    assert http_response.status_code == 200
    http_spec = http_response.json()
    assert http_spec["host"] == "ai.example.com"
    assert http_spec["schemes"] == ["http"]

    assert https_response.status_code == 200
    https_spec = https_response.json()
    assert https_spec["host"] == "ai.example.com"
    assert https_spec["schemes"] == ["https"]


@pytest.fixture
def schema_cache():
    with override_settings(CACHES=SCHEMA_CACHES):
        caches["openapi"].clear()
        try:
            yield
        finally:
            caches["openapi"].clear()


@override_settings(API_SCHEMA_PUBLIC=True, ALLOWED_HOSTS=["*"])
def test_cached_schema_reuses_single_build_across_hosts_ports_and_schemes(
    schema_cache, client
):
    """Distinct hosts, ports, and schemes share one cached build per format."""
    orig_get_schema = OpenAPISchemaGenerator.get_schema
    build_calls: list[object] = []

    def _counting_get_schema(self, *args, **kwargs):
        build_calls.append(kwargs.get("request"))
        return orig_get_schema(self, *args, **kwargs)

    host_a = "api-a.example.com:8001"
    host_b = "api-b.example.com:8002"

    with (
        patch.object(OpenAPISchemaGenerator, "get_endpoints", return_value={}),
        patch.object(OpenAPISchemaGenerator, "get_schema", _counting_get_schema),
    ):
        # 1. JSON format builds once across distinct hosts, ports, schemes, and HEAD.
        json_a_http = client.get("/swagger.json", HTTP_HOST=host_a)
        json_a_https = client.get("/swagger.json", HTTP_HOST=host_a, secure=True)
        json_b_http = client.get("/swagger.json", HTTP_HOST=host_b)
        json_b_https = client.get("/swagger.json", HTTP_HOST=host_b, secure=True)
        json_a_repeat = client.get("/swagger.json", HTTP_HOST=host_a)
        json_b_head = client.head("/swagger.json", HTTP_HOST=host_b, secure=True)
        assert len(build_calls) == 1

        # 2. YAML format builds once across distinct hosts, ports, schemes, and HEAD.
        build_calls.clear()
        yaml_a_http = client.get("/swagger.yaml", HTTP_HOST=host_a)
        yaml_b_https = client.get("/swagger.yaml", HTTP_HOST=host_b, secure=True)
        yaml_a_repeat = client.get("/swagger.yaml", HTTP_HOST=host_a)
        yaml_b_head = client.head("/swagger.yaml", HTTP_HOST=host_b, secure=True)
        assert len(build_calls) == 1

        # 3. /docs/ HTML avoids rebuilds on new hosts; ?format=openapi builds once.
        build_calls.clear()
        docs_a = client.get("/docs/", HTTP_HOST=host_a, HTTP_ACCEPT="text/html")
        docs_html_builds = len(build_calls)
        assert docs_html_builds <= 1
        docs_b = client.get(
            "/docs/",
            HTTP_HOST=host_b,
            secure=True,
            HTTP_ACCEPT="text/html",
        )
        assert len(build_calls) == docs_html_builds

        build_calls.clear()
        openapi_a = client.get("/docs/?format=openapi", HTTP_HOST=host_a)
        openapi_b = client.get("/docs/?format=openapi", HTTP_HOST=host_b, secure=True)
        assert len(build_calls) == 1

    for resp, expected_host, expected_scheme in (
        (json_a_http, host_a, "http"),
        (json_a_https, host_a, "https"),
        (json_b_http, host_b, "http"),
        (json_b_https, host_b, "https"),
        (json_a_repeat, host_a, "http"),
        (openapi_a, host_a, "http"),
        (openapi_b, host_b, "https"),
    ):
        assert resp.status_code == 200
        spec = resp.json()
        assert spec["host"] == expected_host
        assert spec["schemes"] == [expected_scheme]

    assert json_b_head.status_code == 200
    assert json_b_head.content == b""
    assert json_b_head["Content-Length"] == str(len(json_b_https.content))

    for resp, expected_host, expected_scheme in (
        (yaml_a_http, host_a, "http"),
        (yaml_b_https, host_b, "https"),
        (yaml_a_repeat, host_a, "http"),
    ):
        assert resp.status_code == 200
        parsed = yaml.safe_load(resp.content)
        assert parsed["host"] == expected_host
        assert parsed["schemes"] == [expected_scheme]

    assert yaml_b_head.status_code == 200
    assert yaml_b_head.content == b""
    assert yaml_b_head["Content-Length"] == str(len(yaml_b_https.content))

    assert docs_a.status_code == docs_b.status_code == 200
    assert docs_a["Content-Type"].startswith("text/html")
    assert docs_b["Content-Type"].startswith("text/html")


@override_settings(API_SCHEMA_PUBLIC=False, ALLOWED_HOSTS=["*"])
def test_cached_schema_closed_mode_enforces_auth_before_cache_access(
    schema_cache, client
):
    """Closed deployments reject anonymous callers before checking the cache."""
    cache = caches["openapi"]
    with (
        patch.object(cache, "get", wraps=cache.get) as cache_get,
        patch.object(OpenAPISchemaGenerator, "get_schema") as build,
    ):
        for route in ("/swagger.json", "/swagger.yaml"):
            resp = client.get(route, HTTP_HOST="api-a.example.com:8001")
            assert resp.status_code in (401, 403)
            assert resp["Cache-Control"] == "private, no-store"
            assert resp["Pragma"] == "no-cache"
    cache_get.assert_not_called()
    build.assert_not_called()


def test_rewrite_schema_origin_is_thread_safe_and_keeps_nested_fields():
    """Origin rewriting never mutates cached bytes or nested schema properties."""
    cached_json = (
        b'{"swagger": "2.0", "host": "seed.example.com:8000", "schemes": ["http"], '
        b'"definitions": {"Endpoint": {"type": "object", "properties": '
        b'{"host": {"type": "string"}, "schemes": {"type": "array"}}}}}'
    )
    cached_yaml = (
        b"swagger: '2.0'\n"
        b"host: seed.example.com:8000\n"
        b"schemes:\n"
        b"- http\n"
        b"definitions:\n"
        b"  Endpoint:\n"
        b"    properties:\n"
        b"      host:\n"
        b"        type: string\n"
        b"      schemes:\n"
        b"        type: array\n"
    )
    origins = [
        ("http", "api-a.example.com:8001"),
        ("https", "api-a.example.com:8001"),
        ("http", "api-b.example.com:8002"),
        ("https", "api-b.example.com:8002"),
    ]

    def _verify(origin: tuple[str, str]) -> None:
        scheme, host = origin
        json_out = tfc_urls._rewrite_schema_origin(
            cached_json,
            media_type="application/json",
            scheme=scheme,
            host=host,
        )
        parsed_json = yaml.safe_load(json_out)
        assert parsed_json["host"] == host
        assert parsed_json["schemes"] == [scheme]
        json_props = parsed_json["definitions"]["Endpoint"]["properties"]
        assert json_props["host"] == {"type": "string"}
        assert json_props["schemes"] == {"type": "array"}

        yaml_out = tfc_urls._rewrite_schema_origin(
            cached_yaml,
            media_type="application/yaml",
            scheme=scheme,
            host=host,
        )
        parsed_yaml = yaml.safe_load(yaml_out)
        assert parsed_yaml["host"] == host
        assert parsed_yaml["schemes"] == [scheme]
        yaml_props = parsed_yaml["definitions"]["Endpoint"]["properties"]
        assert yaml_props["host"] == {"type": "string"}
        assert yaml_props["schemes"] == {"type": "array"}

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(_verify, origins * 4))


@override_settings(API_SCHEMA_PUBLIC=True, ALLOWED_HOSTS=["*"])
def test_warm_schema_hits_swap_markers_without_reparsing_json_or_yaml(
    schema_cache, client
):
    """Warm JSON/YAML hits swap pre-templated markers without calling full rewrite."""
    hosts = [
        ("alpha.example.com", False, "http"),
        ("beta.example.com:8443", True, "https"),
        ("[::1]:8000", False, "http"),
        ("12345", True, "https"),
        ("schema-scheme-mark", True, "https"),
        ("x.schema-scheme-mark:82", False, "http"),
    ]
    with (
        patch.object(OpenAPISchemaGenerator, "get_endpoints", return_value={}),
        patch.object(
            tfc_urls,
            "_rewrite_schema_origin",
            wraps=tfc_urls._rewrite_schema_origin,
        ) as rewrite_spy,
    ):
        json_responses = [
            client.get("/swagger.json", HTTP_HOST=host, secure=secure)
            for host, secure, _ in hosts
        ]
        json_head = client.head(
            "/swagger.json", HTTP_HOST="beta.example.com:8443", secure=True
        )
        assert rewrite_spy.call_count == 1

        rewrite_spy.reset_mock()
        yaml_responses = [
            client.get("/swagger.yaml", HTTP_HOST=host, secure=secure)
            for host, secure, _ in hosts
        ]
        yaml_head = client.head(
            "/swagger.yaml", HTTP_HOST="beta.example.com:8443", secure=True
        )
        assert rewrite_spy.call_count == 1

    for resp, (expected_host, _, expected_scheme) in zip(
        json_responses, hosts, strict=True
    ):
        assert resp.status_code == 200
        spec = resp.json()
        assert spec["host"] == expected_host
        assert isinstance(spec["host"], str)
        assert spec["schemes"] == [expected_scheme]

    assert json_head.status_code == 200
    assert json_head.content == b""
    assert json_head["Content-Length"] == str(len(json_responses[1].content))

    for resp, (expected_host, _, expected_scheme) in zip(
        yaml_responses, hosts, strict=True
    ):
        assert resp.status_code == 200
        parsed = yaml.safe_load(resp.content)
        assert parsed["host"] == expected_host
        assert isinstance(parsed["host"], str)
        assert parsed["schemes"] == [expected_scheme]

    assert yaml_head.status_code == 200
    assert yaml_head.content == b""
    assert yaml_head["Content-Length"] == str(len(yaml_responses[1].content))


@override_settings(API_SCHEMA_PUBLIC=True, ALLOWED_HOSTS=["*"])
def test_cached_schema_empty_host_and_legacy_untemplated_entry_fallback(
    schema_cache, client
):
    """Empty hosts, marker collisions, and untemplated entries fall back cleanly."""
    templated_json = {
        "content": (
            b'{"swagger": "2.0", "host": "schema-host-mark.invalid", '
            b'"schemes": ["schema-scheme-mark"]}'
        ),
        "content_type": "application/json",
        "origin_templated": True,
    }
    templated_yaml = {
        "content": (
            b"swagger: '2.0'\n"
            b'host: "schema-host-mark.invalid"\n'
            b"schemes:\n"
            b'- "schema-scheme-mark"\n'
        ),
        "content_type": "application/yaml",
        "origin_templated": True,
    }

    empty_json = yaml.safe_load(
        tfc_urls._apply_cached_schema_origin(
            templated_json,
            media_type="application/json",
            scheme="https",
            host="",
        )
    )
    assert "host" not in empty_json
    assert empty_json["schemes"] == ["https"]

    empty_yaml = yaml.safe_load(
        tfc_urls._apply_cached_schema_origin(
            templated_yaml,
            media_type="application/yaml",
            scheme="https",
            host="",
        )
    )
    assert "host" not in empty_yaml
    assert empty_yaml["schemes"] == ["https"]

    with patch.object(
        tfc_urls,
        "_rewrite_schema_origin",
        wraps=tfc_urls._rewrite_schema_origin,
    ) as rewrite_spy:
        scheme_named_host = yaml.safe_load(
            tfc_urls._apply_cached_schema_origin(
                templated_json,
                media_type="application/json",
                scheme="https",
                host=tfc_urls._SCHEME_MARK,
            )
        )
        assert scheme_named_host["host"] == tfc_urls._SCHEME_MARK
        assert scheme_named_host["schemes"] == ["https"]
        assert rewrite_spy.call_count == 0

        host_named_scheme = yaml.safe_load(
            tfc_urls._apply_cached_schema_origin(
                templated_json,
                media_type="application/json",
                scheme=tfc_urls._HOST_MARK,
                host="api.example.com",
            )
        )
        assert host_named_scheme["host"] == "api.example.com"
        assert host_named_scheme["schemes"] == [tfc_urls._HOST_MARK]
        assert rewrite_spy.call_count == 1

    legacy_json = b'{"swagger": "2.0", "host": "old.example.com", "schemes": ["http"]}'
    legacy_yaml = b"swagger: '2.0'\nhost: old.example.com\nschemes:\n- http\n"
    caches["openapi"].set(
        "openapi-schema:schema:.json:application/json",
        {
            "content": legacy_json,
            "content_type": "application/json",
            "content_length": len(legacy_json),
            "status": 200,
        },
    )
    caches["openapi"].set(
        "openapi-schema:schema:.yaml:application/yaml",
        {
            "content": legacy_yaml,
            "content_type": "application/yaml",
            "content_length": len(legacy_yaml),
            "status": 200,
        },
    )
    with patch.object(
        OpenAPISchemaGenerator,
        "get_schema",
        side_effect=AssertionError("legacy cache entry should not rebuild"),
    ):
        json_resp = client.get(
            "/swagger.json", HTTP_HOST="new.example.com:8443", secure=True
        )
        yaml_resp = client.get(
            "/swagger.yaml", HTTP_HOST="new.example.com:8443", secure=True
        )

    assert json_resp.status_code == 200
    assert json_resp.json()["host"] == "new.example.com:8443"
    assert json_resp.json()["schemes"] == ["https"]

    assert yaml_resp.status_code == 200
    parsed_legacy_yaml = yaml.safe_load(yaml_resp.content)
    assert parsed_legacy_yaml["host"] == "new.example.com:8443"
    assert parsed_legacy_yaml["schemes"] == ["https"]


@pytest.mark.parametrize(
    ("route", "cache_key", "is_yaml"),
    [
        ("/swagger.json", "openapi-schema:schema:.json:application/json", False),
        ("/swagger.yaml", "openapi-schema:schema:.yaml:application/yaml", True),
    ],
)
@pytest.mark.parametrize(
    "poison_host",
    [
        "schema-host-mark.invalid",
        "schema-scheme-mark",
        "x.schema-scheme-mark:82",
    ],
)
@override_settings(API_SCHEMA_PUBLIC=True, ALLOWED_HOSTS=["*"])
def test_cold_cache_marker_host_cannot_poison_fast_path(
    schema_cache, client, route, cache_key, is_yaml, poison_host
):
    """Cold requests carrying marker hostnames still cache a fast-path template."""
    with (
        patch.object(OpenAPISchemaGenerator, "get_endpoints", return_value={}),
        patch.object(
            tfc_urls,
            "_rewrite_schema_origin",
            wraps=tfc_urls._rewrite_schema_origin,
        ) as rewrite_spy,
    ):
        first = client.get(route, HTTP_HOST=poison_host)
        cached_entry = caches["openapi"].get(cache_key)
        second = client.get(route, HTTP_HOST="alpha.example.com", secure=True)

    assert cached_entry is not None
    assert cached_entry["origin_templated"] is True
    assert rewrite_spy.call_count == 1

    assert first.status_code == 200
    assert first["Content-Length"] == str(len(first.content))
    first_parsed = yaml.safe_load(first.content) if is_yaml else first.json()
    assert first_parsed["host"] == poison_host
    assert first_parsed["schemes"] == ["http"]

    assert second.status_code == 200
    assert second["Content-Length"] == str(len(second.content))
    second_parsed = yaml.safe_load(second.content) if is_yaml else second.json()
    assert second_parsed["host"] == "alpha.example.com"
    assert second_parsed["schemes"] == ["https"]


@pytest.mark.parametrize(
    ("route", "cache_key", "is_yaml", "description"),
    [
        (
            "/swagger.json",
            "openapi-schema:schema:.json:application/json",
            False,
            tfc_urls._HOST_MARK,
        ),
        (
            "/swagger.yaml",
            "openapi-schema:schema:.yaml:application/yaml",
            True,
            f'"{tfc_urls._HOST_MARK}"',
        ),
    ],
)
@override_settings(API_SCHEMA_PUBLIC=True, ALLOWED_HOSTS=["*"])
def test_schema_body_marker_collision_keeps_raw_bytes_and_falls_back(
    schema_cache, client, route, cache_key, is_yaml, description
):
    """A genuine marker in the schema body disables templating without leaking it."""
    schema = openapi.Swagger(
        info=openapi.Info("Reference", "v1", description=description),
        _prefix="/",
    )
    with patch.object(
        OpenAPISchemaGenerator, "get_schema", return_value=schema
    ) as build:
        first = client.get(route, HTTP_HOST="alpha.example.com")
        cached_entry = caches["openapi"].get(cache_key)
        second = client.get(route, HTTP_HOST="beta.example.com:8443", secure=True)

    assert build.call_count == 1
    assert cached_entry is not None
    assert cached_entry["origin_templated"] is False
    assert tfc_urls._QUOTED_SCHEME_MARK_BYTES not in cached_entry["content"]

    first_parsed = yaml.safe_load(first.content) if is_yaml else first.json()
    assert first.status_code == 200
    assert first_parsed["host"] == "alpha.example.com"
    assert first_parsed["schemes"] == ["http"]
    assert first_parsed["info"]["description"] == description

    second_parsed = yaml.safe_load(second.content) if is_yaml else second.json()
    assert second.status_code == 200
    assert second_parsed["host"] == "beta.example.com:8443"
    assert second_parsed["schemes"] == ["https"]
    assert second_parsed["info"]["description"] == description


def test_explicit_generator_url_still_sets_fixed_host_for_committed_spec():
    """CLI schema generation with --url still pins host and scheme as before."""
    spec = OpenAPISchemaGenerator(
        info=tfc_urls.info_api,
        url="http://localhost:8000",
        patterns=[path("tracer/score-analytics/", ScoreAnalyticsView.as_view())],
    ).get_schema(public=True)
    assert spec["host"] == "localhost:8000"
    assert spec["schemes"] == ["http"]


@pytest.mark.parametrize(
    ("route_path", "view_cls", "expected_def", "inner_def"),
    [
        (
            "tracer/score-analytics/",
            ScoreAnalyticsView,
            "ScoreAnalyticsEnvelope",
            "ScoreAnalyticsResponse",
        ),
        (
            "tracer/score-analytics/written/",
            ScoreWrittenView,
            "ScoreWrittenEnvelope",
            "ScoreWrittenPage",
        ),
        (
            "tracer/score-analytics/where/",
            ScoreWhereView,
            "ScoreWhereEnvelope",
            "ScoreWhere",
        ),
        (
            "tracer/score-analytics/overview/",
            ScoreOverviewView,
            "ScoreOverviewEnvelope",
            "ScoreOverviewResponse",
        ),
    ],
)
def test_score_analytics_routes_document_status_result_envelope(
    route_path, view_cls, expected_def, inner_def
):
    schema = _build_schema([path(route_path, view_cls.as_view())])
    def_name, definition = _response_definition(schema, route_path)

    assert def_name == expected_def
    assert set(definition["properties"].keys()) == {"status", "result"}
    assert definition["properties"]["result"]["$ref"] == f"#/definitions/{inner_def}"
    assert inner_def in schema.definitions


@pytest.mark.parametrize(
    ("prefix", "viewset", "basename", "route_suffix", "expected_def", "item_def"),
    [
        (
            "agentcc/webhooks",
            AgentccWebhookViewSet,
            "agentcc-webhook",
            "agentcc/webhooks/",
            "AgentccWebhookListResponse",
            "AgentccWebhook",
        ),
        (
            "agentcc/webhook-events",
            AgentccWebhookEventViewSet,
            "agentcc-webhook-event",
            "agentcc/webhook-events/",
            "AgentccWebhookEventListResponse",
            "AgentccWebhookEvent",
        ),
        (
            "agentcc/provider-credentials",
            AgentccProviderCredentialViewSet,
            "agentcc-provider-credential",
            "agentcc/provider-credentials/",
            "AgentccProviderCredentialListResponse",
            "AgentccProviderCredential",
        ),
        (
            "agentcc/custom-properties",
            AgentccCustomPropertySchemaViewSet,
            "agentcc-custom-property",
            "agentcc/custom-properties/",
            "AgentccCustomPropertySchemaListResponse",
            "AgentccCustomPropertySchema",
        ),
        (
            "agentcc/shadow-experiments",
            AgentccShadowExperimentViewSet,
            "agentcc-shadow-experiment",
            "agentcc/shadow-experiments/",
            "AgentccShadowExperimentListResponse",
            "AgentccShadowExperiment",
        ),
    ],
)
def test_agentcc_list_viewsets_document_status_result_array_envelope(
    prefix, viewset, basename, route_suffix, expected_def, item_def
):
    router = DefaultRouter()
    router.register(prefix, viewset, basename=basename)
    schema = _build_schema(router.urls)
    def_name, definition = _response_definition(schema, route_suffix)

    assert def_name == expected_def
    assert set(definition["properties"].keys()) == {"status", "result"}
    result_prop = definition["properties"]["result"]
    assert result_prop["type"] == "array"
    assert result_prop["items"]["$ref"] == f"#/definitions/{item_def}"
    assert item_def in schema.definitions


def test_agentcc_org_config_active_documents_nullable_status_result_envelope():
    router = DefaultRouter()
    router.register(
        "agentcc/org-configs", AgentccOrgConfigViewSet, basename="agentcc-org-config"
    )
    schema = _build_schema(router.urls)
    def_name, definition = _response_definition(schema, "agentcc/org-configs/active/")

    assert def_name == "AgentccOrgConfigActiveResponse"
    assert set(definition["properties"].keys()) == {"status", "result"}
    result_prop = definition["properties"]["result"]
    assert result_prop["$ref"] == "#/definitions/AgentccOrgConfig"
    assert "AgentccOrgConfig" in schema.definitions
    payload = {"status": True, "result": None}
    serializer = AgentccOrgConfigActiveResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors


def test_observability_provider_list_documents_status_result_metadata_and_providers():
    router = DefaultRouter()
    router.register(
        "tracer/observability-provider",
        ObservabilityProviderViewSet,
        basename="observability-provider",
    )
    schema = _build_schema(router.urls)
    def_name, definition = _response_definition(
        schema, "tracer/observability-provider/"
    )

    assert def_name == "ObservabilityProviderListResponse"
    assert set(definition["properties"].keys()) == {"status", "result"}
    result_ref = definition["properties"]["result"]["$ref"].rsplit("/", 1)[-1]
    result_def = schema.definitions[result_ref]
    assert set(result_def["properties"].keys()) == {"metadata", "providers"}
    providers_prop = result_def["properties"]["providers"]
    assert providers_prop["type"] == "array"
    assert providers_prop["items"]["$ref"] == "#/definitions/ObservabilityProvider"
    assert "ObservabilityProvider" in schema.definitions


def test_prompt_base_template_list_and_categories_document_status_result_envelopes():
    router = DefaultRouter()
    router.register(
        "model-hub/prompt-base-templates",
        PromptBaseTemplateViewSet,
        basename="prompt-base-template",
    )
    schema = _build_schema(router.urls)

    list_name, list_def = _response_definition(
        schema, "model-hub/prompt-base-templates/"
    )
    assert list_name == "PromptBaseTemplateListResponse"
    assert set(list_def["properties"].keys()) == {"status", "result"}
    result_ref = list_def["properties"]["result"]["$ref"].rsplit("/", 1)[-1]
    result_def = schema.definitions[result_ref]
    assert set(result_def["properties"].keys()) == {
        "data",
        "total_count",
        "total_pages",
    }
    data_prop = result_def["properties"]["data"]
    assert data_prop["items"]["$ref"] == "#/definitions/PromptBaseTemplate"
    assert "PromptBaseTemplate" in schema.definitions

    cat_name, cat_def = _response_definition(
        schema, "model-hub/prompt-base-templates/get-all-categories/"
    )
    assert cat_name == "PromptBaseTemplateCategoriesResponse"
    assert set(cat_def["properties"].keys()) == {"status", "result"}
    assert cat_def["properties"]["result"]["type"] == "array"
    assert cat_def["properties"]["result"]["items"]["type"] == "string"


@pytest.mark.parametrize(
    ("serializer_cls", "sample"),
    [
        (
            AgentccWebhookListResponseSerializer,
            {"status": True, "result": []},
        ),
        (
            AgentccWebhookEventListResponseSerializer,
            {"status": True, "result": []},
        ),
        (
            AgentccProviderCredentialListResponseSerializer,
            {"status": True, "result": []},
        ),
        (
            AgentccCustomPropertySchemaListResponseSerializer,
            {"status": True, "result": []},
        ),
        (
            AgentccShadowExperimentListResponseSerializer,
            {"status": True, "result": []},
        ),
        (
            ObservabilityProviderListResponseSerializer,
            {
                "status": True,
                "result": {
                    "metadata": {
                        "total_count": 0,
                        "current_page": 0,
                        "page_size": 20,
                        "total_pages": 0,
                        "next_page": None,
                    },
                    "providers": [],
                },
            },
        ),
        (
            PromptBaseTemplateListResponseSerializer,
            {
                "status": True,
                "result": {"data": [], "total_count": 0, "total_pages": 0},
            },
        ),
        (
            PromptBaseTemplateCategoriesResponseSerializer,
            {"status": True, "result": ["General", "Support"]},
        ),
    ],
)
def test_envelope_serializers_accept_live_response_shapes(serializer_cls, sample):
    serializer = serializer_cls(data=sample)
    assert serializer.is_valid(), serializer.errors
