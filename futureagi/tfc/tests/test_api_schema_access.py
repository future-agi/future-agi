"""The API schema is public on self-hosted installs and signed-in only on
Future AGI Cloud, with a setting either way."""

import pytest
from rest_framework.test import APIClient

SCHEMA_URLS = ["/swagger.json", "/docs/"]


@pytest.mark.django_db
class TestAPISchemaAccess:
    @pytest.mark.parametrize("url", SCHEMA_URLS)
    def test_anonymous_request_is_refused_when_not_public(self, settings, url):
        settings.API_SCHEMA_PUBLIC = False
        response = APIClient().get(url)
        assert response.status_code in (401, 403)

    def test_signed_in_user_reads_the_schema_when_not_public(
        self, settings, auth_client
    ):
        settings.API_SCHEMA_PUBLIC = False
        response = auth_client.get("/swagger.json")
        assert response.status_code == 200
        assert response.json()["paths"]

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
