"""The API schema is public on self-hosted installs and signed-in only on
Future AGI Cloud, with a setting either way."""

import pytest
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from accounts.services.token_service import issue_tokens

SCHEMA_URLS = ["/swagger.json", "/docs/"]


@pytest.mark.django_db
class TestAPISchemaAccess:
    @pytest.mark.parametrize("url", SCHEMA_URLS)
    def test_anonymous_request_is_refused_when_not_public(self, settings, url):
        settings.API_SCHEMA_PUBLIC = False
        response = APIClient().get(url)
        assert response.status_code in (401, 403)

    @pytest.mark.parametrize(
        "headers",
        [
            {"HTTP_X_API_KEY": "x"},
            {"HTTP_X_API_KEY": "bad-key", "HTTP_X_SECRET_KEY": "bad-secret"},
            {"HTTP_AUTHORIZATION": "Bearer bad"},
        ],
    )
    def test_invalid_credentials_are_refused_when_not_public(self, settings, headers):
        settings.API_SCHEMA_PUBLIC = False
        response = APIClient().get("/swagger.json", **headers)
        assert response.status_code in (401, 403)

    def test_signed_in_user_reads_the_schema_when_not_public(
        self, settings, auth_client
    ):
        settings.API_SCHEMA_PUBLIC = False
        response = auth_client.get("/swagger.json")
        assert response.status_code == 200
        assert response["Cache-Control"] == "private, no-store"
        assert response.json()["paths"]

    def test_real_bearer_jwt_and_api_key_read_schema_when_not_public(
        self, settings, user, workspace
    ):
        settings.API_SCHEMA_PUBLIC = False
        token = issue_tokens(user)["access"]
        jwt_json = APIClient().get(
            "/swagger.json", HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        assert jwt_json.status_code == 200
        assert jwt_json["Cache-Control"] == "private, no-store"
        assert jwt_json.json()["paths"]

        jwt_docs = APIClient().get(
            "/docs/", HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_ACCEPT="text/html"
        )
        assert jwt_docs.status_code == 200
        assert jwt_docs["Content-Type"].startswith("text/html")
        assert jwt_docs["Cache-Control"] == "private, no-store"

        key = OrgApiKey.no_workspace_objects.create(
            name="schema-access-key",
            organization=user.organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        api_key_json = APIClient().get(
            "/swagger.json",
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
        )
        assert api_key_json.status_code == 200
        assert api_key_json["Cache-Control"] == "private, no-store"
        assert api_key_json.json()["paths"]

    def test_public_setting_serves_anonymous_requests(self, settings):
        settings.API_SCHEMA_PUBLIC = True
        response = APIClient().get("/swagger.json")
        assert response.status_code == 200
        assert response.json()["paths"]


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, True),
        ({"CLOUD_DEPLOYMENT": ""}, True),
        ({"CLOUD_DEPLOYMENT": "US"}, False),
        ({"CLOUD_DEPLOYMENT": " eu "}, False),
        ({"CLOUD_DEPLOYMENT": "false"}, True),
        ({"CLOUD_DEPLOYMENT": "US", "API_SCHEMA_PUBLIC": "true"}, True),
        ({"API_SCHEMA_PUBLIC": "false"}, False),
    ],
)
def test_default_follows_the_deployment(environ, expected):
    from tfc.ee_loader import api_schema_public

    assert api_schema_public(environ) is expected
