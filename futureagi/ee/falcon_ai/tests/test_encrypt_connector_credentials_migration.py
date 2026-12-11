"""The data migration that encrypts connector OAuth credentials in place."""

import base64
import importlib

import pytest
from django.apps import apps
from django.test import override_settings

from ee.falcon_ai import oauth_client
from ee.falcon_ai.models import MCPConnector

migration = importlib.import_module(
    "ee.falcon_ai.migrations.0010_encrypt_connector_oauth_credentials"
)

KEY = base64.urlsafe_b64encode(b"3" * 32).decode()
ACCESS, REFRESH, SECRET = "synthetic-access", "synthetic-refresh", "synthetic-secret"


@pytest.fixture(autouse=True)
def key_in_environment(monkeypatch):
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", KEY)


def _b64(value):
    return base64.b64encode(value.encode("utf-8")).decode("utf-8")


@pytest.fixture
def legacy_connector(user, workspace):
    return MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="Synthetic legacy connector",
        server_url="https://mcp.example.com/mcp",
        auth_type="oauth",
        created_by=user,
        oauth_access_token=_b64(ACCESS),
        oauth_refresh_token=_b64(REFRESH),
        oauth_client_secret=_b64(SECRET),
    )


def _stored(connector):
    connector.refresh_from_db()
    return (
        connector.oauth_access_token,
        connector.oauth_refresh_token,
        connector.oauth_client_secret,
    )


@pytest.mark.django_db
@override_settings(INTEGRATION_ENCRYPTION_KEY=KEY)
def test_legacy_values_are_encrypted_in_place(legacy_connector):
    migration.encrypt_stored_credentials(apps, None)

    stored = _stored(legacy_connector)
    for value, plain in zip(stored, (ACCESS, REFRESH, SECRET), strict=True):
        assert value.startswith(oauth_client.ENCRYPTED_PREFIX)
        assert plain not in value and _b64(plain) not in value
        assert oauth_client._decode_token(value) == plain


@pytest.mark.django_db
@override_settings(INTEGRATION_ENCRYPTION_KEY=KEY)
def test_running_it_again_changes_nothing(legacy_connector):
    migration.encrypt_stored_credentials(apps, None)
    first = _stored(legacy_connector)
    migration.encrypt_stored_credentials(apps, None)
    assert _stored(legacy_connector) == first


@pytest.mark.django_db
@override_settings(INTEGRATION_ENCRYPTION_KEY=KEY)
def test_empty_values_stay_empty(user, workspace):
    connector = MCPConnector.objects.create(
        organization=user.organization,
        workspace=workspace,
        name="Synthetic connector without tokens",
        server_url="https://mcp.example.com/mcp",
        auth_type="oauth",
        created_by=user,
    )
    migration.encrypt_stored_credentials(apps, None)
    assert _stored(connector) == ("", "", "")


@pytest.mark.django_db
def test_without_a_key_no_row_changes(legacy_connector):
    with override_settings(INTEGRATION_ENCRYPTION_KEY=""):
        migration.encrypt_stored_credentials(apps, None)
    assert _stored(legacy_connector) == (_b64(ACCESS), _b64(REFRESH), _b64(SECRET))


@pytest.mark.django_db
@override_settings(INTEGRATION_ENCRYPTION_KEY=KEY)
def test_a_key_made_by_settings_counts_as_no_key(legacy_connector, monkeypatch):
    # The key is in settings but not in the environment: settings made it for
    # this process alone, so nothing is encrypted with it.
    monkeypatch.delenv("INTEGRATION_ENCRYPTION_KEY", raising=False)
    migration.encrypt_stored_credentials(apps, None)
    assert _stored(legacy_connector) == (_b64(ACCESS), _b64(REFRESH), _b64(SECRET))


@pytest.mark.django_db
@override_settings(INTEGRATION_ENCRYPTION_KEY=KEY)
def test_reverse_restores_the_older_encoding(legacy_connector):
    migration.encrypt_stored_credentials(apps, None)
    migration.decrypt_to_legacy(apps, None)
    assert _stored(legacy_connector) == (_b64(ACCESS), _b64(REFRESH), _b64(SECRET))
