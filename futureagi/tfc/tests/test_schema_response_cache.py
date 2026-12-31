import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.conf import settings
from django.core.cache import caches
from django.test import Client, override_settings
from drf_yasg import openapi
from drf_yasg.generators import OpenAPISchemaGenerator
from rest_framework.exceptions import APIException
from rest_framework.test import APIClient

from accounts.authentication import APIKeyAuthentication
from accounts.models.user import OrgApiKey
from accounts.services.token_service import issue_tokens

# The schema cache as production settings define it; test settings omit it.
SCHEMA_CACHES = {
    **settings.CACHES,
    "openapi": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "openapi-responses-test",
        "OPTIONS": {"MAX_ENTRIES": 12},
    },
}


@pytest.fixture
def schema_cache():
    with override_settings(CACHES=SCHEMA_CACHES):
        caches["openapi"].clear()
        try:
            yield
        finally:
            caches["openapi"].clear()


@pytest.mark.parametrize(
    ("path", "media_type"),
    [
        ("/swagger.json", "application/json"),
        ("/swagger.yaml", "application/yaml"),
        ("/docs/?format=openapi", "application/openapi+json"),
        ("/docs/", "application/openapi+json"),
    ],
)
def test_swagger_response_cache(schema_cache, client, settings, path, media_type):
    settings.API_SCHEMA_PUBLIC = True
    client.defaults["HTTP_HOST"] = f"{uuid4().hex}.example.test"
    schema = openapi.Swagger(info=openapi.Info("Reference", "v1"), _prefix="/")
    with patch.object(
        OpenAPISchemaGenerator, "get_schema", return_value=schema
    ) as build:
        if path == "/docs/":
            html = client.get(path, HTTP_ACCEPT="text/html")
            assert html["Content-Type"].startswith("text/html")
            build.reset_mock()

        cold = client.get(path, HTTP_ACCEPT=media_type)
        warm = client.get(path, HTTP_ACCEPT=media_type)
        assert cold.status_code == warm.status_code == 200
        assert cold["Content-Type"].split(";")[0] == media_type
        assert "no-store" in cold["Cache-Control"]
        assert "no-store" in warm["Cache-Control"]
        assert "max-age=86400" not in cold["Cache-Control"]
        assert cold.content == warm.content
        build.assert_called_once()

        schema.info.version = "v2"
        with patch("time.time", return_value=time.time() + 24 * 60 * 60 + 1):
            refreshed = client.get(path, HTTP_ACCEPT=media_type)
        assert refreshed.status_code == 200
        assert build.call_count == 2
        assert refreshed.content != cold.content

        with patch.object(APIKeyAuthentication, "authenticate") as auth:
            client.get(path, HTTP_ACCEPT=media_type, HTTP_X_API_KEY="docs-client")
        auth.assert_not_called()


@pytest.mark.parametrize(
    "header",
    [{"HTTP_X_API_KEY": "x"}, {"HTTP_AUTHORIZATION": "Bearer bad"}],
)
def test_public_schema_cache_ignores_invalid_credentials(
    schema_cache, client, settings, header
):
    settings.API_SCHEMA_PUBLIC = True
    schema = openapi.Swagger(info=openapi.Info("Reference", "v1"), _prefix="/")
    path = f"/swagger.json?invalid-header={uuid4().hex}"
    with patch.object(
        OpenAPISchemaGenerator, "get_schema", return_value=schema
    ) as build:
        responses = [
            client.get(path, **header),
            client.get(path, **header),
        ]
    assert [response.status_code for response in responses] == [200, 200]
    assert build.call_count == 1


def test_public_schema_cache_ignores_query_and_cookie(schema_cache, client, settings):
    settings.API_SCHEMA_PUBLIC = True
    schema = openapi.Swagger(info=openapi.Info("Reference", "v1"), _prefix="/")
    with patch.object(
        OpenAPISchemaGenerator, "get_schema", return_value=schema
    ) as build:
        first = client.get(
            f"/swagger.json?variant={uuid4().hex}",
            HTTP_COOKIE="session=first",
        )
        second = client.get(
            f"/swagger.json?variant={uuid4().hex}",
            HTTP_COOKIE="session=second",
        )
    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    build.assert_called_once()


def test_head_reuses_warm_get_schema_cache(schema_cache, client, settings):
    settings.API_SCHEMA_PUBLIC = True
    schema = openapi.Swagger(info=openapi.Info("Reference", "v1"), _prefix="/")
    with patch.object(
        OpenAPISchemaGenerator, "get_schema", return_value=schema
    ) as build:
        get_response = client.get("/swagger.json")
        heads = [
            client.head(
                f"/swagger.json?variant={uuid4().hex}",
                HTTP_COOKIE=f"session={index}",
            )
            for index in range(2)
        ]

    assert get_response.status_code == 200
    assert get_response.content
    assert build.call_count == 1
    for head in heads:
        assert head.status_code == 200
        assert head.content == b""
        assert head["Content-Type"] == get_response["Content-Type"]
        assert head["Content-Length"] == str(len(get_response.content))
        assert head["Cache-Control"] == get_response["Cache-Control"]


def test_cold_head_populates_full_schema_for_following_get(
    schema_cache, client, settings
):
    settings.API_SCHEMA_PUBLIC = True
    schema = openapi.Swagger(info=openapi.Info("Reference", "v1"), _prefix="/")
    with patch.object(
        OpenAPISchemaGenerator, "get_schema", return_value=schema
    ) as build:
        head = client.head("/swagger.json?cold-head=1")
        get_response = client.get("/swagger.json?cold-get=2")

    assert head.status_code == get_response.status_code == 200
    assert head.content == b""
    assert get_response.content
    assert head["Content-Length"] == str(len(get_response.content))
    assert build.call_count == 1


def test_closed_head_refuses_anonymous_before_schema_cache_access(
    schema_cache, settings
):
    settings.API_SCHEMA_PUBLIC = False
    cache = caches["openapi"]
    with patch.object(cache, "get", wraps=cache.get) as cache_get:
        with patch.object(OpenAPISchemaGenerator, "get_schema") as build:
            response = APIClient().head("/swagger.json")

    assert response.status_code in (401, 403)
    assert build.call_count == 0
    cache_get.assert_not_called()


def test_schema_cache_singleflight_for_concurrent_cold_requests(schema_cache, settings):
    settings.API_SCHEMA_PUBLIC = True
    schema = openapi.Swagger(info=openapi.Info("Reference", "v1"), _prefix="/")
    path = f"/swagger.json?singleflight={uuid4().hex}"
    started = Event()
    release = Event()

    def build_schema(*args, **kwargs):
        started.set()
        assert release.wait(timeout=5)
        return schema

    def fetch_schema():
        return Client().get(path)

    with patch.object(
        OpenAPISchemaGenerator, "get_schema", side_effect=build_schema
    ) as build:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(fetch_schema) for _ in range(2)]
            assert started.wait(timeout=5)
            release.set()
            responses = [future.result(timeout=5) for future in futures]

    assert [response.status_code for response in responses] == [200, 200]
    build.assert_called_once()


@pytest.mark.django_db
def test_closed_schema_cache_authenticates_real_credentials_and_shares_cache(
    schema_cache, settings, user, workspace
):
    settings.API_SCHEMA_PUBLIC = False
    schema = openapi.Swagger(info=openapi.Info("Reference", "v1"), _prefix="/")
    token = issue_tokens(user)["access"]
    key = OrgApiKey.no_workspace_objects.create(
        name="schema-cache-key",
        organization=user.organization,
        workspace=workspace,
        user=user,
        type="user",
    )

    with patch.object(
        OpenAPISchemaGenerator, "get_schema", return_value=schema
    ) as build:
        anon_cold = APIClient().get("/swagger.json")
        assert anon_cold.status_code in (401, 403)
        assert anon_cold["Cache-Control"] == "private, no-store"
        assert anon_cold["Pragma"] == "no-cache"
        assert build.call_count == 0

        bad_bearer = APIClient().get(
            "/swagger.json", HTTP_AUTHORIZATION="Bearer invalid-token"
        )
        assert bad_bearer.status_code in (401, 403)
        assert build.call_count == 0

        bad_api_key = APIClient().get(
            "/swagger.json",
            HTTP_X_API_KEY="bad-key",
            HTTP_X_SECRET_KEY="bad-secret",
        )
        assert bad_api_key.status_code in (401, 403)
        assert build.call_count == 0

        first = APIClient().get("/swagger.json", HTTP_AUTHORIZATION=f"Bearer {token}")
        assert first.status_code == 200
        assert first["Cache-Control"] == "private, no-store"
        assert first["Pragma"] == "no-cache"
        assert build.call_count == 1

        second = APIClient().get(
            "/swagger.json",
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
        )
        assert second.status_code == 200
        assert second["Cache-Control"] == "private, no-store"
        assert second["Pragma"] == "no-cache"
        assert second.content == first.content
        assert build.call_count == 1

        anon_warm = APIClient().get("/swagger.json")
        assert anon_warm.status_code in (401, 403)

        docs = APIClient().get(
            "/docs/", HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_ACCEPT="text/html"
        )
        assert docs.status_code == 200
        assert docs["Content-Type"].startswith("text/html")
        assert docs["Cache-Control"] == "private, no-store"


def test_docs_accept_negotiation_keeps_html_cache_separate(
    schema_cache, client, settings
):
    settings.API_SCHEMA_PUBLIC = True
    schema = openapi.Swagger(info=openapi.Info("Reference", "v1"), _prefix="/")
    with patch.object(OpenAPISchemaGenerator, "get_schema", return_value=schema):
        openapi_docs = client.get("/docs/", HTTP_ACCEPT="application/openapi+json")
        assert openapi_docs.status_code == 200
        assert openapi_docs["Content-Type"].split(";")[0] == "application/openapi+json"

        json_docs = client.get("/docs/", HTTP_ACCEPT="application/json")
        assert json_docs.status_code in (200, 406)
        if json_docs.status_code == 200:
            assert json_docs["Content-Type"].split(";")[0] == "application/json"

        unacceptable = client.get("/docs/", HTTP_ACCEPT="text/plain")
        assert unacceptable.status_code == 406

        bad_format = client.get("/docs/?format=unknown")
        assert bad_format.status_code == 404

        html_docs = client.get("/docs/", HTTP_ACCEPT="text/html")
        assert html_docs.status_code == 200
        assert html_docs["Content-Type"].startswith("text/html")

        html_warm = client.get("/docs/", HTTP_ACCEPT="text/html")
        assert html_warm.status_code == 200
        assert html_warm["Content-Type"].startswith("text/html")
        assert html_warm.content == html_docs.content

        openapi_warm = client.get("/docs/", HTTP_ACCEPT="application/openapi+json")
        assert openapi_warm.status_code == 200
        assert openapi_warm["Content-Type"].split(";")[0] == "application/openapi+json"
        assert openapi_warm.content == openapi_docs.content


def test_non_get_methods_and_error_responses_are_never_cached(
    schema_cache, client, settings
):
    settings.API_SCHEMA_PUBLIC = True
    schema = openapi.Swagger(info=openapi.Info("Reference", "v1"), _prefix="/")
    with patch.object(
        OpenAPISchemaGenerator, "get_schema", return_value=schema
    ) as build:
        assert client.options("/swagger.json").status_code == 200
        head = client.head("/swagger.json")
        assert head.status_code == 200
        assert head.content == b""
        assert client.post("/swagger.json").status_code == 405
        build.reset_mock()

        first_get = client.get("/swagger.json")
        second_get = client.get("/swagger.json")
        assert first_get.status_code == second_get.status_code == 200
        assert b"Reference" in first_get.content
        assert first_get.content == second_get.content
        build.assert_not_called()

    caches["openapi"].clear()
    with patch.object(
        OpenAPISchemaGenerator,
        "get_schema",
        side_effect=[APIException("temporary failure"), schema],
    ) as build:
        errored = client.get("/swagger.json")
        assert errored.status_code == 500
        recovered = client.get("/swagger.json")
        assert recovered.status_code == 200
        assert b"Reference" in recovered.content
        assert build.call_count == 2


@override_settings(CACHES={k: v for k, v in settings.CACHES.items() if k != "openapi"})
def test_schema_is_served_without_the_schema_cache(client):
    # Settings that define no schema cache still serve the schema, uncached.
    schema = openapi.Swagger(info=openapi.Info("Reference", "v1"), _prefix="/")
    with patch.object(
        OpenAPISchemaGenerator, "get_schema", return_value=schema
    ) as build:
        assert client.get("/swagger.json").status_code == 200
        assert client.get("/swagger.json").status_code == 200
    assert build.call_count == 2
