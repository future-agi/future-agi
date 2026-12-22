import json
import uuid
from unittest.mock import MagicMock, patch

import pytest
import requests as http_requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.db import DataError
from pydantic import ValidationError
from urllib3.exceptions import ReadTimeoutError

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.contracts.gateway_admin import ProviderConfig
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.services.config_push import (
    OrgConfigRejected,
    _assemble_providers,
    clear_last_bulk_sync,
    remember_last_bulk_sync,
    validate_org_config,
)
from agentcc.services.credential_manager import (
    SECRET_CREDENTIAL_FIELDS,
    STORED_CREDENTIAL_FIELDS,
    mask_key,
)
from agentcc.services.provider_key_hint import strip_key_hint
from agentcc.services.url_safety import (
    PROVIDER_URL_ERROR,
    ensure_provider_base_url_allowed,
)
from agentcc.views.provider_credential import (
    AgentccProviderCredentialViewSet,
    ModelListing,
    _join_api_endpoint,
)
from conftest import WorkspaceAwareAPIClient
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

_PUSH_TARGET = (
    "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
    "._push_config_to_gateway"
)
_GATEWAY_PUSH_TARGET = (
    "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config"
)


def _partial_listing(ids):
    listing = ModelListing(ids)
    listing.complete = False
    return listing


def _service_account_json(indent=None):
    """A synthetic Google service-account key, with an RSA key made for it."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    return json.dumps(
        {
            "type": "service_account",
            "project_id": "demo-project",
            "client_email": "synthetic@demo-project.iam.gserviceaccount.com",
            "private_key": pem,
            "token_uri": "https://oauth2.googleapis.com/token",
        },
        indent=indent,
    )


@pytest.fixture
def secondary_org_context(user):
    org_b = Organization.objects.create(name="Second Organization")
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_b,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    workspace_b = Workspace.objects.create(
        name="Second Workspace",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.objects.create(
        workspace=workspace_b,
        user=user,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=membership,
        is_active=True,
    )
    return org_b, workspace_b


@pytest.fixture
def secondary_org_client(user, secondary_org_context):
    _, workspace_b = secondary_org_context
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace_b)
    yield client
    client.stop_workspace_injection()


@pytest.mark.integration
@pytest.mark.api
class TestAgentccProviderCredentialOrganizationIsolation:
    def test_list_only_returns_active_request_organization_credentials(
        self, user, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        AgentccProviderCredential.no_workspace_objects.create(
            organization=user.organization,
            provider_name="openai",
            display_name="Org A OpenAI",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-org-a"}),
            api_format="openai",
        )
        AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="anthropic",
            display_name="Org B Anthropic",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-org-b"}),
            api_format="anthropic",
        )

        response = secondary_org_client.get("/agentcc/provider-credentials/")

        assert response.status_code == 200, response.json()
        result = response.json()["result"]
        if isinstance(result, dict) and "results" in result:
            result = result["results"]
        names = {item["provider_name"] for item in result}
        assert names == {"anthropic"}

    def test_create_uses_active_request_organization(
        self, user, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway",
            return_value=True,
        ):
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/",
                {
                    "provider_name": "openai",
                    "display_name": "Org B OpenAI",
                    "credentials": {"api_key": "sk-org-b"},
                    "api_format": "openai",
                },
                format="json",
            )

        assert response.status_code == 201, response.json()

        credential = AgentccProviderCredential.no_workspace_objects.get(
            provider_name="openai", deleted=False
        )
        assert credential.organization_id == org_b.id
        assert credential.organization_id != user.organization_id

    def test_fetch_models_reads_credential_from_active_request_organization(
        self, user, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        AgentccProviderCredential.no_workspace_objects.create(
            organization=user.organization,
            provider_name="openai",
            display_name="Org A OpenAI",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-org-a"}),
            api_format="openai",
        )
        AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="openai",
            display_name="Org B OpenAI",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-org-b"}),
            base_url="https://api.org-b.example/v1",
            api_format="openai",
        )

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._fetch_models_from_provider",
            return_value=["gpt-4o"],
        ) as mock_fetch:
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "openai"},
                format="json",
            )

        assert response.status_code == 200, response.json()
        # Signature: (provider_name, base_url, api_key, api_format, api_path_prefix)
        mock_fetch.assert_called_once_with(
            "openai",
            "https://api.org-b.example/v1",
            "sk-org-b",
            "openai",
            None,
        )

    def test_fetch_models_forwards_raw_values_without_provider_name(
        self, secondary_org_client
    ):
        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._fetch_models_from_provider",
            return_value=["gemini-custom"],
        ) as mock_fetch:
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {
                    "base_url": "https://models.example.com/",
                    "api_key": "custom-key",
                    "api_format": "google",
                },
                format="json",
            )

        assert response.status_code == 200, response.json()
        mock_fetch.assert_called_once_with(
            None,
            "https://models.example.com",
            "custom-key",
            "google",
            None,
        )

    @pytest.mark.parametrize(
        "listing, stored",
        [
            (ModelListing(["gpt-6", "gpt-6-sol"]), True),
            (_partial_listing(["gpt-6"]), False),
            (http_requests.HTTPError("listing failed"), False),
        ],
    )
    def test_fetch_models_stores_only_a_complete_listing(
        self, secondary_org_context, secondary_org_client, listing, stored
    ):
        org_b, _ = secondary_org_context
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="openai",
            display_name="Org B OpenAI",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-org-b"}),
            base_url="https://api.org-b.example/v1",
            api_format="openai",
            extra_config={"discovered_models": ["gpt-5"]},
        )
        fetch = (
            {"side_effect": listing}
            if isinstance(listing, Exception)
            else {"return_value": listing}
        )
        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._fetch_models_from_provider",
            **fetch,
        ):
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "openai"},
                format="json",
            )

        cred.refresh_from_db()
        if stored:
            assert response.status_code == 200, response.json()
            assert cred.extra_config["discovered_models"] == ["gpt-6", "gpt-6-sol"]
            assert cred.extra_config["models_catalog_authoritative"] is True
        else:
            # A partial or failed listing never replaces the stored catalog,
            # so bundled ids it would hide stay choosable.
            assert strip_key_hint(cred.extra_config) == {"discovered_models": ["gpt-5"]}

    def test_fetch_models_returns_bad_request_when_saved_credential_cannot_decrypt(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="openai",
            display_name="Org B OpenAI",
            encrypted_credentials=b"invalid-ciphertext",
            api_format="openai",
        )

        with (
            patch(
                "agentcc.views.provider_credential.CredentialManager.decrypt",
                side_effect=ValueError("decrypt failed"),
            ),
            patch(
                "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._fetch_models_from_provider",
            ) as mock_fetch,
        ):
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "openai"},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert "could not be decrypted" in response.json()["message"]
        mock_fetch.assert_not_called()

    def test_retrieve_returns_metadata_without_decrypted_credentials(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="openai",
            display_name="Org B OpenAI",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-org-b"}),
            api_format="openai",
        )

        response = secondary_org_client.get(f"/agentcc/provider-credentials/{cred.id}/")

        assert response.status_code == 200, response.json()
        data = response.json()["result"]
        assert data["provider_name"] == "openai"
        assert data["display_name"] == "Org B OpenAI"
        # Encrypted-credential bytes must not appear in the response.
        assert "encrypted_credentials" not in data
        # Credentials field is masked (present but value redacted); the
        # plaintext api_key must never appear on the wire, nor any part of it.
        creds = data.get("credentials") or {}
        assert creds.get("api_key") == "__encrypted__"
        assert "sk-org-b" not in str(data)
        assert "rg-b" not in str(data)

    def test_retrieve_cross_tenant_returns_404(
        self, user, secondary_org_context, secondary_org_client
    ):
        # Credential belongs to org A; secondary_org_client is scoped to org B.
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=user.organization,
            provider_name="openai",
            display_name="Org A OpenAI",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-org-a"}),
            api_format="openai",
        )

        response = secondary_org_client.get(f"/agentcc/provider-credentials/{cred.id}/")
        assert response.status_code == 404

    def test_update_writes_safe_fields_and_pushes_config(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="openai",
            display_name="Old Display",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": "sk-untouched"}
            ),
            api_format="openai",
            models_list=["gpt-4o-mini"],
        )

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway",
            return_value=True,
        ) as mock_push:
            response = secondary_org_client.put(
                f"/agentcc/provider-credentials/{cred.id}/",
                {
                    "provider_name": "openai",
                    "display_name": "New Display",
                    "models_list": ["gpt-4o"],
                    "api_format": "openai",
                },
                format="json",
            )

        assert response.status_code == 200, response.json()
        # PUT is handled as PATCH, so it is wrapped by _gm.success_response.
        data = response.json()["result"]
        assert data["display_name"] == "New Display"

        cred.refresh_from_db()
        assert cred.display_name == "New Display"
        assert cred.models_list == ["gpt-4o"]
        # PUT goes through partial_update, so it pushes to the gateway too.
        assert mock_push.call_count == 1

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_update_other_org_credential_returns_404_without_writes_or_gateway_push(
        self, user, secondary_org_client, method
    ):
        original = CredentialManager.encrypt({"api_key": "sk-synthetic-unchanged"})
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=user.organization,
            provider_name="openai",
            display_name="Unchanged",
            encrypted_credentials=original,
            api_format="openai",
        )
        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway"
        ) as mock_push:
            response = getattr(secondary_org_client, method)(
                f"/agentcc/provider-credentials/{cred.id}/",
                {"display_name": "Not allowed"},
                format="json",
            )

        cred.refresh_from_db()
        assert cred.display_name == "Unchanged"
        assert bytes(cred.encrypted_credentials) == bytes(original)
        mock_push.assert_not_called()
        assert response.status_code == 404, response.json()
        assert response.json()["message"] == "Provider credential not found"

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_update_missing_credential_returns_404_without_gateway_push(
        self, secondary_org_client, method
    ):
        from uuid import uuid4

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway"
        ) as mock_push:
            response = getattr(secondary_org_client, method)(
                f"/agentcc/provider-credentials/{uuid4()}/",
                {"display_name": "Missing"},
                format="json",
            )

        mock_push.assert_not_called()
        assert response.status_code == 404, response.json()
        assert response.json()["message"] == "Provider credential not found"

    def test_patch_updates_single_field_leaving_others_intact(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="openai",
            display_name="Original Display",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-org-b"}),
            api_format="openai",
            default_timeout_seconds=30,
            max_concurrent=5,
        )

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway",
            return_value=True,
        ):
            response = secondary_org_client.patch(
                f"/agentcc/provider-credentials/{cred.id}/",
                {"default_timeout_seconds": 45},
                format="json",
            )

        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert cred.default_timeout_seconds == 45
        assert cred.max_concurrent == 5  # untouched
        assert cred.display_name == "Original Display"  # untouched

    def test_destroy_soft_deletes_and_pushes_config(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="anthropic",
            display_name="To Delete",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-x"}),
            api_format="anthropic",
        )

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway",
            return_value=True,
        ) as mock_push:
            response = secondary_org_client.delete(
                f"/agentcc/provider-credentials/{cred.id}/"
            )

        assert response.status_code == 200, response.json()
        assert response.json()["result"]["deleted"] is True
        assert response.json()["result"]["gateway_synced"] is True
        mock_push.assert_called_once()

        cred.refresh_from_db()
        # Soft-delete, not hard-delete.
        assert cred.deleted is True
        assert cred.deleted_at is not None
        # List should now exclude it.
        list_response = secondary_org_client.get("/agentcc/provider-credentials/")
        list_ids = {item["id"] for item in list_response.json()["result"]}
        assert str(cred.id) not in list_ids

    def test_list_unauthenticated(self, api_client, db):
        response = api_client.get("/agentcc/provider-credentials/")
        assert response.status_code in (401, 403)

    def test_create_encrypts_credentials_before_persisting(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        raw_api_key = "sk-plaintext-must-not-appear-at-rest"

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway",
            return_value=True,
        ):
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/",
                {
                    "provider_name": "openai",
                    "display_name": "Org B OpenAI",
                    "credentials": {"api_key": raw_api_key},
                    "api_format": "openai",
                },
                format="json",
            )
        assert response.status_code == 201, response.json()

        cred = AgentccProviderCredential.no_workspace_objects.get(
            provider_name="openai", organization=org_b, deleted=False
        )
        # The raw api_key must not sit in the DB in plaintext, either as
        # the encrypted-credentials bytes or anywhere else.
        assert raw_api_key.encode() not in cred.encrypted_credentials
        # But CredentialManager.decrypt should yield the original.
        assert CredentialManager.decrypt(cred.encrypted_credentials) == {
            "api_key": raw_api_key
        }

    def test_api_path_prefix_round_trips_through_credential_api(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway",
            return_value=True,
        ):
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/",
                {
                    "provider_name": "perplexity",
                    "credentials": {"api_key": "sk-perplexity"},
                    "api_format": "openai",
                    "extra_config": {"api_path_prefix": ""},
                },
                format="json",
            )

        assert response.status_code == 201, response.json()
        credential = AgentccProviderCredential.no_workspace_objects.get(
            organization=org_b, provider_name="perplexity", deleted=False
        )
        assert strip_key_hint(credential.extra_config) == {"api_path_prefix": ""}

        read_response = secondary_org_client.get(
            f"/agentcc/provider-credentials/{credential.id}/"
        )
        assert read_response.status_code == 200, read_response.json()
        assert read_response.json()["result"]["extra_config"] == {"api_path_prefix": ""}

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway",
            return_value=True,
        ):
            # A new prefix moves the saved key to a new path, so the key is
            # sent with it.
            update_response = secondary_org_client.patch(
                f"/agentcc/provider-credentials/{credential.id}/",
                {
                    "extra_config": {"api_path_prefix": "/v1"},
                    "credentials": {"api_key": "sk-perplexity-next"},
                },
                format="json",
            )

        assert update_response.status_code == 200, update_response.json()
        credential.refresh_from_db()
        assert strip_key_hint(credential.extra_config) == {"api_path_prefix": "/v1"}


@pytest.mark.parametrize(
    "base_url,prefix,expected",
    [
        # No prefix stated: the default applies, exactly as the gateway does.
        ("https://provider.example", None, "https://provider.example/v1/models"),
        # The case this PR exists for.
        (
            "https://provider.example",
            "/openai/v1",
            "https://provider.example/openai/v1/models",
        ),
        # Explicitly empty means no version segment at all.
        ("https://provider.example", "", "https://provider.example/models"),
        # A base_url that already carries the prefix must not repeat it.
        ("https://api.openai.com/v1", "/v1", "https://api.openai.com/v1/models"),
        ("https://api.openai.com/v1", None, "https://api.openai.com/v1/models"),
        # Normalisation: missing leading slash, trailing slash, whitespace.
        (
            "https://provider.example/",
            "openai/v1/",
            "https://provider.example/openai/v1/models",
        ),
        ("https://provider.example", "  /v2  ", "https://provider.example/v2/models"),
    ],
)
def test_join_api_endpoint_matches_the_gateway(base_url, prefix, expected):
    assert _join_api_endpoint(base_url, prefix, "/models") == expected


@pytest.mark.integration
@pytest.mark.api
class TestFetchModelsHonoursThePathPrefix:
    """Discovery has to probe the same versioned path the proxy will use."""

    def _credential(self, org, extra_config):
        return AgentccProviderCredential.no_workspace_objects.create(
            organization=org,
            provider_name="perplexity",
            display_name="Perplexity",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-pplx"}),
            api_format="openai",
            base_url="https://provider.example",
            extra_config=extra_config,
        )

    def test_saved_credential_prefix_reaches_the_fetch(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        self._credential(org_b, {"api_path_prefix": "/openai/v1"})

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._fetch_models_from_provider",
            return_value=["sonar"],
        ) as mock_fetch:
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "perplexity"},
                format="json",
            )

        assert response.status_code == 200, response.json()
        args, _ = mock_fetch.call_args
        assert args[4] == "/openai/v1"

    def test_body_prefix_with_a_typed_key_overrides_the_saved_one(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        self._credential(org_b, {"api_path_prefix": "/v1"})

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._fetch_models_from_provider",
            return_value=[],
        ) as mock_fetch:
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {
                    "provider_name": "perplexity",
                    "api_path_prefix": "",
                    "api_key": "sk-typed",
                },
                format="json",
            )

        assert response.status_code == 200, response.json()
        args, _ = mock_fetch.call_args
        # "" is the value the user typed, not a missing field to fill from the DB.
        assert args[4] == ""
        assert args[2] == "sk-typed"

    @pytest.mark.parametrize(
        "body",
        [
            {"api_path_prefix": ""},
            {"api_path_prefix": "/openai/v1"},
            {"base_url": "https://elsewhere.example"},
            {"api_format": "anthropic"},
        ],
    )
    def test_the_saved_key_is_not_listed_at_an_unsaved_destination(
        self, secondary_org_context, secondary_org_client, body
    ):
        org_b, _ = secondary_org_context
        self._credential(org_b, {"api_path_prefix": "/v1"})
        session = MagicMock()

        with (
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session",
                return_value=session,
            ) as build_session,
            patch("agentcc.views.provider_credential.http_requests") as plain_http,
        ):
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "perplexity", **body},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        build_session.assert_not_called()
        session.get.assert_not_called()
        plain_http.get.assert_not_called()

    @pytest.mark.parametrize(
        "body",
        [
            {"api_path_prefix": "/v1/"},
            {"api_path_prefix": "v1"},
            {"base_url": "HTTPS://Provider.Example/"},
            {"api_format": "openai"},
        ],
    )
    def test_the_saved_destination_resent_is_listed_with_the_saved_key(
        self, secondary_org_context, secondary_org_client, body
    ):
        org_b, _ = secondary_org_context
        self._credential(org_b, {"api_path_prefix": "/v1"})

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._fetch_models_from_provider",
            return_value=["sonar"],
        ) as mock_fetch:
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "perplexity", **body},
                format="json",
            )

        assert response.status_code == 200, response.json()
        args, _ = mock_fetch.call_args
        assert args[1:] == (
            "https://provider.example",
            "sk-pplx",
            "openai",
            "/v1",
        )

    def test_a_credential_saved_before_the_field_existed_still_gets_the_default(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        self._credential(org_b, {})

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._fetch_models_from_provider",
            return_value=[],
        ) as mock_fetch:
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "perplexity"},
                format="json",
            )

        assert response.status_code == 200, response.json()
        args, _ = mock_fetch.call_args
        assert args[4] is None

    def test_the_prefix_lands_in_the_url_discovery_actually_requests(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        self._credential(org_b, {"api_path_prefix": "/openai/v1"})

        session = MagicMock()
        session.get.return_value.json.return_value = {"data": [{"id": "sonar"}]}

        with (
            patch("agentcc.views.provider_credential.ensure_public_http_url"),
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session",
                return_value=session,
            ),
        ):
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "perplexity"},
                format="json",
            )

        assert response.status_code == 200, response.json()
        assert response.json()["result"]["models"] == ["sonar"]
        called_url = session.get.call_args[0][0]
        assert called_url == "https://provider.example/openai/v1/models"


@pytest.mark.integration
@pytest.mark.api
class TestFetchModelsPrivateProviderURLs:
    """Model discovery for local providers (Ollama, vLLM, a Docker service)."""

    def _fetch(self, client, base_url):
        return client.post(
            "/agentcc/provider-credentials/fetch_models/",
            {"base_url": base_url, "api_key": "sk-local", "api_format": "openai"},
            format="json",
        )

    @pytest.fixture(autouse=True)
    def dns(self, provider_dns):
        return provider_dns({"mock-llm": ["172.20.0.5"]}, passthrough=True)

    def test_private_base_url_is_refused_with_the_opt_in_to_set(
        self, monkeypatch, secondary_org_client
    ):
        monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
        response = self._fetch(secondary_org_client, "http://mock-llm:8080")

        assert response.status_code == 400
        assert "AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS=true" in str(response.json())

    def test_private_base_url_is_fetched_with_the_opt_in(
        self, monkeypatch, secondary_org_client
    ):
        monkeypatch.setenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", "true")
        session = MagicMock()
        session.get.return_value.json.return_value = {"data": [{"id": "mock-custom"}]}

        with patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ) as build_session:
            response = self._fetch(secondary_org_client, "http://mock-llm:8080")

        assert response.status_code == 200, response.json()
        assert response.json()["result"]["models"] == ["mock-custom"]
        assert build_session.call_args.kwargs["allow_private"] is True
        assert session.get.call_args[0][0] == "http://mock-llm:8080/v1/models"

    def test_metadata_address_is_refused_even_with_the_opt_in(
        self, monkeypatch, secondary_org_client
    ):
        monkeypatch.setenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", "true")
        response = self._fetch(secondary_org_client, "http://169.254.169.254")

        assert response.status_code == 400
        assert "never allowed" in str(response.json())


@pytest.mark.integration
@pytest.mark.api
class TestFetchModelsKeepsTheSavedKeyOnItsBaseURL:
    """A caller who can use a saved credential cannot point its key elsewhere."""

    def test_saved_key_is_not_sent_to_a_request_supplied_base_url(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="openai",
            display_name="OpenAI",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-saved"}),
            api_format="openai",
            base_url="https://api.openai.com/v1",
        )

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._fetch_models_from_provider",
            return_value=[],
        ) as mock_fetch:
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "openai", "base_url": "https://attacker.example"},
                format="json",
            )
            assert response.status_code == 400
            mock_fetch.assert_not_called()

            # The saved base URL itself, or a key of the caller's own, is fine.
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "openai", "base_url": "https://api.openai.com/v1/"},
                format="json",
            )
            assert response.status_code == 200, response.json()
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {
                    "provider_name": "openai",
                    "base_url": "https://other.example",
                    "api_key": "sk-typed",
                },
                format="json",
            )
            assert response.status_code == 200, response.json()
            assert mock_fetch.call_args[0][2] == "sk-typed"

    def test_saved_key_is_not_moved_to_google_by_a_request_api_format(
        self, secondary_org_context, secondary_org_client
    ):
        # The google branch sends the key as ?key=, so a request api_format of
        # "google" must not take a saved OpenAI key's discovery call: without
        # a key of the caller's own it is refused, with no call made.
        org_b, _ = secondary_org_context
        AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="openai",
            display_name="OpenAI",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-saved"}),
            api_format="openai",
            base_url="https://api.openai.com/v1",
        )
        session = MagicMock()
        session.get.return_value.json.return_value = {"data": [{"id": "gpt-4o"}]}

        with (
            patch("agentcc.views.provider_credential.ensure_public_http_url"),
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session",
                return_value=session,
            ),
        ):
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"provider_name": "openai", "api_format": "google"},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        session.get.assert_not_called()

    def test_a_callers_own_key_still_takes_the_requested_api_format(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="openai",
            display_name="OpenAI",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-saved"}),
            api_format="openai",
            base_url="https://api.openai.com/v1",
        )

        with patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._fetch_models_from_provider",
            return_value=[],
        ) as mock_fetch:
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {
                    "provider_name": "openai",
                    "api_key": "sk-typed",
                    "api_format": "google",
                },
                format="json",
            )

        assert response.status_code == 200, response.json()
        assert mock_fetch.call_args[0][2:4] == ("sk-typed", "google")

    @pytest.mark.parametrize("body", [{}, {"base_url": ""}, {"base_url": "/"}])
    def test_a_callers_own_key_is_not_listed_without_a_base_url(
        self, secondary_org_client, body
    ):
        # With no base URL the listing would fall back to OpenAI's host,
        # whatever provider the typed key is for.
        session = MagicMock()

        with (
            patch(
                "agentcc.views.provider_credential.build_ssrf_safe_session",
                return_value=session,
            ) as build_session,
            patch("agentcc.views.provider_credential.http_requests") as plain_http,
        ):
            response = secondary_org_client.post(
                "/agentcc/provider-credentials/fetch_models/",
                {"api_key": "sk-typed", "api_format": "openai", **body},
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert "base_url is required" in response.json()["message"]
        build_session.assert_not_called()
        session.get.assert_not_called()
        plain_http.get.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestProviderBaseURLIsCheckedOnSave:
    """A base URL the gateway refuses is refused when the provider is saved,
    rather than saved and then answered with an error on every request."""

    OPT_IN = "AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS"

    @pytest.fixture(autouse=True)
    def dns(self, provider_dns):
        return provider_dns(
            {
                "mock-llm": ["172.20.0.5"],
                "host.docker.internal": ["192.168.65.254"],
                "api.openai.com": ["104.18.6.192"],
            },
            passthrough=True,
        )

    @pytest.fixture(autouse=True)
    def _no_gateway_push(self):
        with (
            patch(
                "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._push_config_to_gateway",
                return_value=True,
            ),
            patch("agentcc.views.gateway.push_org_config", return_value=True),
        ):
            yield

    def _create(self, client, base_url, name="custom"):
        return client.post(
            "/agentcc/provider-credentials/",
            {
                "provider_name": name,
                "credentials": {"api_key": "sk-local"},
                "base_url": base_url,
                "api_format": "openai",
            },
            format="json",
        )

    def _update_provider(self, client, base_url, name="custom", **config):
        return client.post(
            "/agentcc/gateways/default/update-provider/",
            {
                "name": name,
                "config": {
                    "api_key": "sk-local",
                    "api_format": "openai",
                    "models": ["mock-model"],
                    "base_url": base_url,
                    **config,
                },
            },
            format="json",
        )

    def _saved(self, org, name="custom"):
        return AgentccProviderCredential.no_workspace_objects.filter(
            organization=org, provider_name=name, deleted=False
        ).first()

    @pytest.mark.parametrize(
        "base_url",
        [
            "http://mock-llm:8080",
            "http://100.64.77.10:8080",  # RFC 6598 shared address space
            "http://10.0.0.12:11434",
            "http://host.docker.internal:11434",
        ],
    )
    def test_gateway_ui_refuses_a_private_base_url_without_the_opt_in(
        self, monkeypatch, secondary_org_context, secondary_org_client, base_url
    ):
        monkeypatch.delenv(self.OPT_IN, raising=False)
        org_b, _ = secondary_org_context

        response = self._update_provider(secondary_org_client, base_url)

        assert response.status_code == 400, response.json()
        assert f"{self.OPT_IN}=true" in response.json()["message"]
        assert self._saved(org_b) is None

    def test_gateway_ui_saves_a_private_base_url_with_the_opt_in(
        self, monkeypatch, secondary_org_context, secondary_org_client
    ):
        monkeypatch.setenv(self.OPT_IN, "true")
        org_b, _ = secondary_org_context

        response = self._update_provider(secondary_org_client, "http://mock-llm:8080")

        assert response.status_code == 200, response.json()
        assert self._saved(org_b).base_url == "http://mock-llm:8080"

    @pytest.mark.parametrize(
        "base_url",
        [
            "http://127.0.0.1:11434",
            "http://169.254.169.254/latest",
            "http://100.100.100.200",  # Alibaba metadata, inside 100.64.0.0/10
        ],
    )
    def test_gateway_ui_refuses_loopback_and_metadata_even_with_the_opt_in(
        self, monkeypatch, secondary_org_context, secondary_org_client, base_url
    ):
        monkeypatch.setenv(self.OPT_IN, "true")
        org_b, _ = secondary_org_context

        response = self._update_provider(secondary_org_client, base_url)

        assert response.status_code == 400, response.json()
        assert "never allowed" in response.json()["message"]
        assert self._saved(org_b) is None

    def test_gateway_ui_leaves_default_and_unresolvable_urls_to_the_gateway(
        self, monkeypatch, secondary_org_context, secondary_org_client, dns
    ):
        monkeypatch.delenv(self.OPT_IN, raising=False)
        org_b, _ = secondary_org_context

        # No base_url: the provider's default endpoint (config.yaml or built in).
        response = self._update_provider(secondary_org_client, "", name="openai")
        assert response.status_code == 200, response.json()
        dns.assert_not_called()

        # Not resolvable from the backend: the gateway checks it on each request.
        response = self._update_provider(
            secondary_org_client, "https://llm.corp.invalid/v1", name="corp"
        )
        assert response.status_code == 200, response.json()
        assert self._saved(org_b, "corp").base_url == "https://llm.corp.invalid/v1"

    def test_gateway_ui_can_still_edit_a_provider_saved_before_the_check(
        self, monkeypatch, secondary_org_context, secondary_org_client
    ):
        monkeypatch.delenv(self.OPT_IN, raising=False)
        org_b, _ = secondary_org_context
        AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="custom",
            display_name="Local vLLM",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-local"}),
            api_format="openai",
            base_url="http://mock-llm:8080",
        )

        listed = secondary_org_client.get("/agentcc/provider-credentials/")
        assert listed.status_code == 200, listed.json()

        # The edit dialog sends the saved base URL back unchanged.
        response = self._update_provider(
            secondary_org_client, "http://mock-llm:8080/", models=["other-model"]
        )
        assert response.status_code == 200, response.json()
        assert self._saved(org_b).models_list == ["other-model"]

        # Pointing it at another private address is a new URL, and is checked.
        response = self._update_provider(secondary_org_client, "http://10.0.0.12:8080")
        assert response.status_code == 400, response.json()
        assert f"{self.OPT_IN}=true" in response.json()["message"]
        assert self._saved(org_b).base_url == "http://mock-llm:8080/"

    def test_credential_api_refuses_a_private_base_url_without_the_opt_in(
        self, monkeypatch, secondary_org_context, secondary_org_client
    ):
        monkeypatch.delenv(self.OPT_IN, raising=False)
        org_b, _ = secondary_org_context

        response = self._create(secondary_org_client, "http://100.64.77.10:8080")

        assert response.status_code == 400, response.json()
        assert f"{self.OPT_IN}=true" in response.json()["message"]
        assert self._saved(org_b) is None

        monkeypatch.setenv(self.OPT_IN, "true")
        response = self._create(secondary_org_client, "http://100.64.77.10:8080")
        assert response.status_code == 201, response.json()
        assert self._saved(org_b).base_url == "http://100.64.77.10:8080"

    def test_credential_api_leaves_a_single_label_host_to_the_opt_in(
        self, monkeypatch, secondary_org_context, secondary_org_client
    ):
        # A Docker service or Kubernetes Service short name has no dot, like
        # the gateway UI's http://mock-llm:8080. Whether it may be saved is the
        # opt-in's decision, not the URL format's.
        monkeypatch.delenv(self.OPT_IN, raising=False)
        org_b, _ = secondary_org_context

        response = self._create(secondary_org_client, "http://mock-llm:8080")

        assert response.status_code == 400, response.json()
        assert f"{self.OPT_IN}=true" in response.json()["message"]
        assert self._saved(org_b) is None

        monkeypatch.setenv(self.OPT_IN, "true")
        response = self._create(secondary_org_client, "http://mock-llm:8080")
        assert response.status_code == 201, response.json()
        cred = self._saved(org_b)
        assert cred.base_url == "http://mock-llm:8080"

        response = secondary_org_client.patch(
            f"/agentcc/provider-credentials/{cred.id}/",
            {
                "base_url": "http://mock-llm:11434/v1",
                "credentials": {"api_key": "sk-local-next"},
            },
            format="json",
        )
        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert cred.base_url == "http://mock-llm:11434/v1"

    @pytest.mark.parametrize(
        "base_url",
        [
            "mock-llm:8080",
            "ftp://mock-llm/v1",
            "http://:8080",
            "http://mock llm:8080",
            # The gateway's url.Parse refuses control characters, so a saved
            # one would fail every request through the provider.
            "http://mock\x01llm:8080",
            "\x01http://mock-llm:8080",
            "http://mock-llm:8080/v1\x7f",
            "http://mock-llm:80a",
            "http://mock-llm:65536",
        ],
    )
    def test_credential_api_still_refuses_what_is_not_an_http_url_with_a_host(
        self, monkeypatch, secondary_org_context, secondary_org_client, base_url
    ):
        monkeypatch.setenv(self.OPT_IN, "true")
        org_b, _ = secondary_org_context

        response = self._create(secondary_org_client, base_url)

        assert response.status_code == 400, response.json()
        assert "Enter a valid URL." in str(response.json())
        assert self._saved(org_b) is None

    def test_credential_api_checks_a_changed_base_url_only(
        self, monkeypatch, secondary_org_context, secondary_org_client
    ):
        monkeypatch.delenv(self.OPT_IN, raising=False)
        org_b, _ = secondary_org_context
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="custom",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-local"}),
            api_format="openai",
            base_url="http://10.0.0.12:8080",
        )
        url = f"/agentcc/provider-credentials/{cred.id}/"

        response = secondary_org_client.patch(
            url,
            {"display_name": "Renamed", "base_url": "http://10.0.0.12:8080"},
            format="json",
        )
        assert response.status_code == 200, response.json()

        response = secondary_org_client.patch(
            url, {"base_url": "http://100.64.77.10:8080"}, format="json"
        )
        assert response.status_code == 400, response.json()
        assert f"{self.OPT_IN}=true" in response.json()["message"]
        cred.refresh_from_db()
        assert cred.base_url == "http://10.0.0.12:8080"
        assert cred.display_name == "Renamed"

        # An allowed new URL still needs the key re-entered: the saved one is
        # not sent to a URL it was not saved for. Nothing is written or pushed.
        saved = bytes(cred.encrypted_credentials)
        with patch(_PUSH_TARGET) as mock_push:
            response = secondary_org_client.patch(
                url, {"base_url": "https://api.openai.com/v1"}, format="json"
            )
        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        mock_push.assert_not_called()
        cred.refresh_from_db()
        assert cred.base_url == "http://10.0.0.12:8080"
        assert bytes(cred.encrypted_credentials) == saved

    def test_credential_api_put_is_checked_like_patch(
        self, monkeypatch, secondary_org_context, secondary_org_client
    ):
        monkeypatch.delenv(self.OPT_IN, raising=False)
        org_b, _ = secondary_org_context
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name="custom",
            display_name="Local vLLM",
            encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-local"}),
            api_format="openai",
            base_url="https://api.openai.com/v1",
        )

        response = secondary_org_client.put(
            f"/agentcc/provider-credentials/{cred.id}/",
            {
                "provider_name": "custom",
                "display_name": "Renamed",
                "base_url": "http://100.64.77.10:8080",
            },
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert f"{self.OPT_IN}=true" in response.json()["message"]
        cred.refresh_from_db()
        assert cred.base_url == "https://api.openai.com/v1"
        assert cred.display_name == "Local vLLM"


@pytest.mark.integration
@pytest.mark.api
class TestUpdateNeedsAKeyToChangeTheDestination:
    """A saved key stays with the base URL and API format it was saved for."""

    SAVED_URL = "https://api.provider.example/v1"
    SAVED_KEY = "sk-synthetic-saved-0001"
    NEW_URL = "https://api.next.example/v1"
    NEW_KEY = "sk-synthetic-next-0002"

    @pytest.fixture(autouse=True)
    def dns(self, provider_dns):
        # No real lookups. A name that does not resolve may still be saved
        # (the gateway checks it on every request), so none is answered.
        return provider_dns({})

    @pytest.fixture(autouse=True)
    def push(self):
        with patch(_PUSH_TARGET, return_value=True) as mock_push:
            yield mock_push

    def _credential(self, org, **fields):
        values = {
            "provider_name": "custom",
            "display_name": "Synthetic",
            "encrypted_credentials": CredentialManager.encrypt(
                {"api_key": self.SAVED_KEY}
            ),
            "base_url": self.SAVED_URL,
            "api_format": "openai",
            "models_list": ["model-a"],
        }
        values.update(fields)
        return AgentccProviderCredential.no_workspace_objects.create(
            organization=org, **values
        )

    def _patch(self, client, cred, body, method="patch"):
        return getattr(client, method)(
            f"/agentcc/provider-credentials/{cred.id}/", body, format="json"
        )

    def _assert_unchanged(self, cred, saved_bytes):
        cred.refresh_from_db()
        assert cred.base_url == self.SAVED_URL
        assert cred.api_format == "openai"
        assert cred.display_name == "Synthetic"
        assert cred.models_list == ["model-a"]
        assert bytes(cred.encrypted_credentials) == saved_bytes
        assert cred.last_rotated_at is None

    @pytest.mark.parametrize(
        "body",
        [
            {"base_url": "https://api.next.example/v1"},
            {"api_format": "anthropic"},
            {"display_name": "Moved", "api_format": "google"},
            # Empty means the provider's default endpoint: also a new URL.
            {"base_url": ""},
        ],
    )
    def test_a_destination_change_without_a_key_is_refused(
        self, secondary_org_context, secondary_org_client, push, body
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(secondary_org_client, cred, body)

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        push.assert_not_called()
        self._assert_unchanged(cred, saved)

    @pytest.mark.parametrize("method", ["patch", "put"])
    def test_unchanged_values_resent_without_a_key_are_saved(
        self, secondary_org_context, secondary_org_client, push, method
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(
            secondary_org_client,
            cred,
            {
                "display_name": "Renamed",
                "base_url": self.SAVED_URL,
                "api_format": "openai",
                "models_list": ["model-b"],
            },
            method=method,
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.display_name == "Renamed"
        assert cred.models_list == ["model-b"]
        assert bytes(cred.encrypted_credentials) == saved

    def test_a_models_edit_is_saved_on_a_row_holding_an_unsupported_credential(
        self, secondary_org_context, secondary_org_client, push
    ):
        # A row saved before credential names were checked holds api_secret,
        # which the gateway has no field for. The push leaves such a row out,
        # but an edit of its other settings is still kept.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": self.SAVED_KEY, "api_secret": "synthetic-secret-0031"}
            ),
        )
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(
            secondary_org_client,
            cred,
            {"models_list": ["model-b"]},
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.models_list == ["model-b"]
        assert bytes(cred.encrypted_credentials) == saved

    def test_the_push_leaves_out_a_row_holding_an_unsupported_credential(
        self, secondary_org_context
    ):
        # api_secret may hold the row's only key, so the row is not sent
        # without it: it is left out, logged by provider and field name only.
        org_b, _ = secondary_org_context
        self._credential(
            org_b,
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": self.SAVED_KEY, "api_secret": "synthetic-secret-0032"}
            ),
        )
        self._credential(org_b, provider_name="openai", display_name="OpenAI")

        with patch("agentcc.services.config_push.logger") as push_logger:
            providers = _assemble_providers(str(org_b.id))

        assert set(providers) == {"openai"}
        events = {
            call.args[0]: call.kwargs for call in push_logger.warning.call_args_list
        }
        assert events["provider_credential_fields_unsupported"] == {
            "org_id": str(org_b.id),
            "provider": "custom",
            "fields": ["api_secret"],
        }
        logged = str(push_logger.mock_calls)
        for value in (self.SAVED_KEY, "synthetic-secret-0032"):
            assert value not in logged

    @pytest.mark.parametrize(
        "base_url",
        [
            "https://api.provider.example/v1/",
            "HTTPS://API.Provider.Example/v1",
            "  https://api.provider.example/v1//  ",
        ],
    )
    def test_trailing_slash_and_case_only_differences_are_unchanged(
        self, secondary_org_context, secondary_org_client, base_url
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(
            secondary_org_client,
            cred,
            {"base_url": base_url, "models_list": ["model-b"]},
        )

        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert cred.models_list == ["model-b"]
        assert bytes(cred.encrypted_credentials) == saved

    def test_the_typesafe_alias_is_not_a_new_format(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b, api_format="systemone")
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(
            secondary_org_client,
            cred,
            {"api_format": "typesafe", "models_list": ["model-b"]},
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.models_list == ["model-b"]
        assert bytes(cred.encrypted_credentials) == saved

    def test_a_path_case_difference_is_a_new_url(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(
            secondary_org_client,
            cred,
            {"base_url": "https://api.provider.example/V1"},
        )

        assert response.status_code == 400, response.json()
        push.assert_not_called()
        self._assert_unchanged(cred, saved)

    @pytest.mark.parametrize(
        "change",
        [
            {"base_url": "https://api.next.example/v1"},
            {"api_format": "anthropic"},
            {"base_url": "https://api.next.example/v1", "api_format": "anthropic"},
        ],
    )
    def test_a_new_destination_with_a_new_key_saves_both(
        self, secondary_org_context, secondary_org_client, push, change
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._patch(
            secondary_org_client,
            cred,
            {**change, "credentials": {"api_key": self.NEW_KEY}},
        )

        assert response.status_code == 200, response.json()
        assert self.NEW_KEY not in response.content.decode()
        assert self.SAVED_KEY not in response.content.decode()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.base_url == change.get("base_url", self.SAVED_URL)
        assert cred.api_format == change.get("api_format", "openai")
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "api_key": self.NEW_KEY
        }
        assert cred.last_rotated_at is not None

    def test_a_key_alone_is_rotated(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._patch(
            secondary_org_client,
            cred,
            {"credentials": {"api_key": self.NEW_KEY}},
        )

        assert response.status_code == 200, response.json()
        assert self.NEW_KEY not in response.content.decode()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.base_url == self.SAVED_URL
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "api_key": self.NEW_KEY
        }
        assert cred.last_rotated_at is not None

    @pytest.mark.parametrize("credentials", [{"api_key": ""}, {"api_key": "   "}, {}])
    @pytest.mark.parametrize(
        "change", [{}, {"base_url": "https://api.next.example/v1"}]
    )
    def test_an_empty_key_is_refused(
        self, secondary_org_context, secondary_org_client, push, credentials, change
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(
            secondary_org_client, cred, {**change, "credentials": credentials}
        )

        assert response.status_code == 400, response.json()
        assert "api_key" in str(response.json())
        push.assert_not_called()
        self._assert_unchanged(cred, saved)

    @pytest.mark.parametrize("masked", ["__encrypted__", "****", "sk-o...ld01"])
    def test_a_masked_key_from_an_older_read_is_refused(
        self, secondary_org_context, secondary_org_client, push, masked
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(
            secondary_org_client,
            cred,
            {"base_url": self.NEW_URL, "credentials": {"api_key": masked}},
        )

        assert response.status_code == 400, response.json()
        if masked == "__encrypted__":
            # The placeholder this row's read shows: the credentials are the
            # read sent back, which keeps the saved key and so cannot carry a
            # move (test_a_read_sent_back_whole_keeps_the_saved_key).
            assert "Re-enter the API key" in response.json()["message"]
        else:
            assert "not the masked value" in str(response.json())
        push.assert_not_called()
        self._assert_unchanged(cred, saved)

    def test_a_read_sent_back_whole_keeps_the_saved_key(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)
        url = f"/agentcc/provider-credentials/{cred.id}/"
        shown = secondary_org_client.get(url).json()["result"]
        assert shown["credentials"]["api_key"] != self.SAVED_KEY

        response = self._patch(
            secondary_org_client, cred, {**shown, "display_name": "Renamed"}, "put"
        )
        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert cred.display_name == "Renamed"
        assert bytes(cred.encrypted_credentials) == saved

        # The masked key is not a new key, so it cannot carry a move.
        response = self._patch(
            secondary_org_client,
            cred,
            {**shown, "base_url": self.NEW_URL},
            "put",
        )
        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        cred.refresh_from_db()
        assert cred.base_url == self.SAVED_URL
        assert bytes(cred.encrypted_credentials) == saved

        # Nor is the masked key saved as a key when the rest of the dict differs.
        response = self._patch(
            secondary_org_client,
            cred,
            {"credentials": {**shown["credentials"], "region": "synthetic"}},
        )
        assert response.status_code == 400, response.json()
        assert "not the masked value" in str(response.json())
        push.assert_called_once()  # only the first, accepted resend pushed
        cred.refresh_from_db()
        assert bytes(cred.encrypted_credentials) == saved

    def test_a_keyless_read_sent_back_whole_is_saved(
        self, secondary_org_context, secondary_org_client, push
    ):
        # A keyless row reads back ``credentials: {}``; sending that back is
        # not an empty key.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="custom-systemone",
            encrypted_credentials=CredentialManager.encrypt({}),
            base_url="https://decider.provider.example",
            api_format="systemone",
        )
        saved = bytes(cred.encrypted_credentials)
        url = f"/agentcc/provider-credentials/{cred.id}/"
        shown = secondary_org_client.get(url).json()["result"]
        assert shown["credentials"] == {}

        response = self._patch(
            secondary_org_client, cred, {**shown, "display_name": "Renamed"}, "put"
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.display_name == "Renamed"
        assert bytes(cred.encrypted_credentials) == saved

    def test_a_keyless_endpoint_moves_without_a_key(
        self, secondary_org_context, secondary_org_client
    ):
        # Nothing is saved to carry over, so there is nothing to re-enter.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="custom-systemone",
            encrypted_credentials=CredentialManager.encrypt({}),
            base_url="https://decider.provider.example",
            api_format="systemone",
        )

        response = self._patch(
            secondary_org_client,
            cred,
            {"base_url": "https://decider.next.example"},
        )

        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert cred.base_url == "https://decider.next.example"

    @pytest.mark.parametrize("method", ["patch", "put"])
    def test_another_orgs_credential_is_404_without_writes(
        self, user, secondary_org_client, push, method
    ):
        cred = self._credential(user.organization)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(
            secondary_org_client,
            cred,
            {
                "base_url": self.NEW_URL,
                "credentials": {"api_key": self.NEW_KEY},
            },
            method=method,
        )

        assert response.status_code == 404, response.json()
        assert response.json()["message"] == "Provider credential not found"
        push.assert_not_called()
        self._assert_unchanged(cred, saved)

    @pytest.mark.parametrize(
        "body",
        [
            {"extra_config": {"api_path_prefix": "/openai/v1"}},
            {"extra_config": {"apiPathPrefix": "/openai/v1"}},
            # "" is no version segment; the saved row uses the default one.
            {"extra_config": {"api_path_prefix": ""}},
            {"display_name": "Moved", "extra_config": {"api_path_prefix": "/v2"}},
        ],
    )
    def test_a_path_prefix_change_without_a_key_is_refused(
        self, secondary_org_context, secondary_org_client, push, body
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(secondary_org_client, cred, body)

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        push.assert_not_called()
        self._assert_unchanged(cred, saved)
        assert strip_key_hint(cred.extra_config) == {}

    def test_dropping_a_saved_path_prefix_without_a_key_is_refused(
        self, secondary_org_context, secondary_org_client, push
    ):
        # extra_config replaces the saved one whole: leaving the prefix out
        # puts the provider back on the default one.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b, extra_config={"api_path_prefix": "/openai/v1"})
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(secondary_org_client, cred, {"extra_config": {}})

        assert response.status_code == 400, response.json()
        push.assert_not_called()
        self._assert_unchanged(cred, saved)
        assert strip_key_hint(cred.extra_config) == {"api_path_prefix": "/openai/v1"}

    @pytest.mark.parametrize(
        "extra_config",
        [
            {"api_path_prefix": "/openai/v1"},
            {"apiPathPrefix": "/openai/v1"},
        ],
    )
    def test_a_path_prefix_change_with_a_new_key_saves_both(
        self, secondary_org_context, secondary_org_client, push, extra_config
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._patch(
            secondary_org_client,
            cred,
            {
                "extra_config": extra_config,
                "credentials": {"api_key": self.NEW_KEY},
            },
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == extra_config
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "api_key": self.NEW_KEY
        }

    @pytest.mark.parametrize(
        ("saved_extra", "sent_extra"),
        [
            # A row without a prefix uses the default, which is what the
            # gateway config read shows and the UI sends back.
            ({}, {"api_path_prefix": "/v1"}),
            ({}, {}),
            ({"api_path_prefix": ""}, {"api_path_prefix": "  "}),
            ({"api_path_prefix": "/openai/v1"}, {"api_path_prefix": "openai/v1/"}),
            ({"api_path_prefix": "/openai/v1"}, {"apiPathPrefix": "/openai/v1"}),
            ({"api_path_prefix": "/v1", "weight": 2}, {"api_path_prefix": "/v1"}),
        ],
    )
    def test_an_unchanged_path_prefix_resent_without_a_key_is_saved(
        self, secondary_org_context, secondary_org_client, push, saved_extra, sent_extra
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b, extra_config=saved_extra)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(
            secondary_org_client,
            cred,
            {"extra_config": sent_extra, "models_list": ["model-b"]},
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == sent_extra
        assert cred.models_list == ["model-b"]
        assert bytes(cred.encrypted_credentials) == saved

    def _rekey_elsewhere(self, cred, **fields):
        """What a concurrent update-provider move with a new key leaves."""
        values = {
            "base_url": self.NEW_URL,
            "encrypted_credentials": CredentialManager.encrypt(
                {"api_key": self.NEW_KEY}
            ),
            **fields,
        }
        AgentccProviderCredential.no_workspace_objects.filter(pk=cred.pk).update(
            **values
        )

    def _assert_rekeyed(self, cred, base_url=NEW_URL, api_format="openai"):
        cred.refresh_from_db()
        assert cred.base_url == base_url
        assert cred.api_format == api_format
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "api_key": self.NEW_KEY
        }

    @pytest.mark.parametrize(
        ("rekey", "body"),
        [
            # A case variant of the old URL is "no move" against the stale
            # copy, and would write the old URL back over the new key.
            ({}, {"base_url": "HTTPS://API.Provider.Example/v1"}),
            ({}, {"base_url": SAVED_URL, "api_format": "openai"}),
            ({"api_format": "anthropic"}, {"api_format": "openai"}),
        ],
    )
    def test_a_stale_read_cannot_revert_a_concurrent_rekey(
        self, secondary_org_context, secondary_org_client, push, rekey, body
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        stale = AgentccProviderCredential.no_workspace_objects.get(pk=cred.pk)
        self._rekey_elsewhere(cred, **rekey)

        with patch.object(
            AgentccProviderCredentialViewSet, "get_object", return_value=stale
        ):
            response = self._patch(
                secondary_org_client, cred, {**body, "models_list": ["model-b"]}
            )

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        push.assert_not_called()
        self._assert_rekeyed(cred, **rekey)
        assert cred.models_list == ["model-a"]

    def test_a_rekey_during_the_url_check_is_not_reverted(
        self, secondary_org_context, secondary_org_client, push
    ):
        # The URL check can wait on DNS; the re-key lands while it does.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        def rekey_meanwhile(*args, **kwargs):
            self._rekey_elsewhere(cred)

        with patch(
            "agentcc.views.provider_credential.ensure_provider_base_url_allowed",
            side_effect=rekey_meanwhile,
        ):
            response = self._patch(
                secondary_org_client,
                cred,
                {"base_url": "HTTPS://API.Provider.Example/v1/"},
            )

        assert response.status_code == 400, response.json()
        push.assert_not_called()
        self._assert_rekeyed(cred)

    def test_a_stale_read_keeps_a_concurrent_rekey_on_an_unrelated_edit(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        stale = AgentccProviderCredential.no_workspace_objects.get(pk=cred.pk)
        self._rekey_elsewhere(cred)

        with patch.object(
            AgentccProviderCredentialViewSet, "get_object", return_value=stale
        ):
            response = self._patch(
                secondary_org_client, cred, {"models_list": ["model-b"]}
            )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        self._assert_rekeyed(cred)
        assert cred.models_list == ["model-b"]


@pytest.mark.integration
@pytest.mark.api
class TestUpdateProviderNeedsAKeyToChangeTheDestination:
    """The gateway UI saves through update-provider; the same rule holds there."""

    URL = "/agentcc/gateways/default/update-provider/"
    SAVED_URL = "https://api.provider.example/v1"
    SAVED_KEY = "sk-synthetic-saved-0001"
    NEW_URL = "https://api.next.example/v1"
    NEW_KEY = "sk-synthetic-next-0002"

    @pytest.fixture(autouse=True)
    def dns(self, provider_dns):
        # No real lookups; an unresolvable name is left to the gateway.
        return provider_dns({})

    @pytest.fixture(autouse=True)
    def push(self):
        with patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
            return_value=True,
        ) as mock_push:
            yield mock_push

    def _credential(self, org, credentials=None, **fields):
        values = {
            "provider_name": "custom",
            "display_name": "Synthetic",
            "encrypted_credentials": CredentialManager.encrypt(
                {"api_key": self.SAVED_KEY} if credentials is None else credentials
            ),
            "base_url": self.SAVED_URL,
            "api_format": "openai",
            "models_list": ["model-a"],
        }
        values.update(fields)
        return AgentccProviderCredential.no_workspace_objects.create(
            organization=org, **values
        )

    def _update(self, client, name="custom", **config):
        body = {
            "base_url": self.SAVED_URL,
            "api_format": "openai",
            "models": ["model-b"],
            **config,
        }
        return client.post(self.URL, {"name": name, "config": body}, format="json")

    def _assert_unchanged(self, cred, saved_bytes):
        cred.refresh_from_db()
        assert cred.base_url == self.SAVED_URL
        assert cred.api_format == "openai"
        assert cred.display_name == "Synthetic"
        assert cred.models_list == ["model-a"]
        assert bytes(cred.encrypted_credentials) == saved_bytes

    @pytest.mark.parametrize(
        "change",
        [
            {"base_url": "https://api.next.example/v1"},
            {"api_format": "anthropic"},
            {"base_url": "https://api.next.example/v1", "api_format": "anthropic"},
            # Empty means the provider's default endpoint: also a new URL.
            {"base_url": ""},
            # A region is not a key, so it cannot carry a move.
            {"base_url": "https://api.next.example/v1", "aws_region": "us-east-1"},
        ],
    )
    def test_a_destination_change_without_a_key_is_refused(
        self, secondary_org_context, secondary_org_client, push, change
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._update(secondary_org_client, **change)

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        push.assert_not_called()
        self._assert_unchanged(cred, saved)

    @pytest.mark.parametrize(
        "base_url",
        [
            "https://api.provider.example/v1",
            "https://api.provider.example/v1/",
            "HTTPS://API.Provider.Example/v1",
        ],
    )
    def test_unchanged_values_resent_without_a_key_are_saved(
        self, secondary_org_context, secondary_org_client, push, base_url
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._update(secondary_org_client, base_url=base_url)

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.models_list == ["model-b"]
        assert bytes(cred.encrypted_credentials) == saved

    def test_an_edit_that_sends_no_display_name_keeps_the_saved_one(
        self, secondary_org_context, secondary_org_client, push
    ):
        # The gateway dialog sends no display name, so a timeout edit must not
        # replace the saved one with the provider ID.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._update(secondary_org_client, default_timeout=30)

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.default_timeout_seconds == 30
        assert cred.display_name == "Synthetic"

    @pytest.mark.parametrize("is_active", [True, False])
    def test_an_add_never_replaces_a_saved_provider(
        self, secondary_org_context, secondary_org_client, push, is_active
    ):
        # The dialog's add says create_only. A provider saved under the same
        # ID, a turned-off one that no provider list shows included, keeps its
        # settings and key.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b, is_active=is_active)
        saved = bytes(cred.encrypted_credentials)

        response = self._update(
            secondary_org_client,
            base_url=self.NEW_URL,
            api_key=self.NEW_KEY,
            create_only=True,
        )

        assert response.status_code == 400, response.json()
        message = response.json()["message"]
        assert "already exists" in message
        if is_active:
            assert "Edit that provider instead" in message
        else:
            assert "turned off" in message
            assert "Edit that provider instead" not in message
        assert self.NEW_KEY not in response.content.decode()
        push.assert_not_called()
        self._assert_unchanged(cred, saved)

    @pytest.mark.parametrize("is_active", [True, False])
    def test_an_add_refuses_case_insensitive_duplicate_provider_name(
        self, secondary_org_context, secondary_org_client, push, is_active
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b, provider_name="Google", is_active=is_active
        )
        saved = bytes(cred.encrypted_credentials)

        response = self._update(
            secondary_org_client,
            name="google",
            base_url=self.NEW_URL,
            api_key=self.NEW_KEY,
            create_only=True,
        )

        assert response.status_code == 400, response.json()
        message = response.json()["message"]
        assert "already exists" in message
        if is_active:
            assert "Edit that provider instead" in message
        else:
            assert "turned off" in message
        push.assert_not_called()
        self._assert_unchanged(cred, saved)
        assert (
            AgentccProviderCredential.no_workspace_objects.filter(
                organization=org_b, provider_name="google", deleted=False
            ).count()
            == 0
        )

    def test_an_add_under_a_new_id_creates_the_provider(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context

        response = self._update(
            secondary_org_client, api_key=self.NEW_KEY, create_only=True
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred = AgentccProviderCredential.no_workspace_objects.get(
            organization=org_b, provider_name="custom", deleted=False
        )
        assert cred.base_url == self.SAVED_URL
        assert "create_only" not in cred.extra_config

    def test_the_typesafe_alias_is_not_a_new_format(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b, api_format="systemone")
        saved = bytes(cred.encrypted_credentials)

        response = self._update(secondary_org_client, api_format="typesafe")

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert bytes(cred.encrypted_credentials) == saved

    @pytest.mark.parametrize(
        "change",
        [
            {"base_url": "https://api.next.example/v1"},
            {"api_format": "anthropic"},
        ],
    )
    def test_a_new_destination_with_a_new_key_saves_only_the_new_key(
        self, secondary_org_context, secondary_org_client, push, change
    ):
        # Nothing saved for the old destination rides along with the new key.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            credentials={"api_key": self.SAVED_KEY, "api_secret": "synthetic-old"},
        )

        response = self._update(secondary_org_client, api_key=self.NEW_KEY, **change)

        assert response.status_code == 200, response.json()
        assert self.NEW_KEY not in response.content.decode()
        assert self.SAVED_KEY not in response.content.decode()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.base_url == change.get("base_url", self.SAVED_URL)
        assert cred.api_format == change.get("api_format", "openai")
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "api_key": self.NEW_KEY
        }

    def test_a_key_alone_is_rotated(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._update(secondary_org_client, api_key=self.NEW_KEY)

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.base_url == self.SAVED_URL
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "api_key": self.NEW_KEY
        }

    def test_an_empty_key_moves_a_keyless_endpoint_without_the_saved_key(
        self, secondary_org_context, secondary_org_client, push
    ):
        # The dialog sends an empty key when a keyless endpoint moves: the
        # saved key is cleared, not sent to the new endpoint.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="custom-systemone",
            base_url="https://decider.provider.example",
            api_format="systemone",
        )

        response = self._update(
            secondary_org_client,
            name="custom-systemone",
            base_url="https://decider.next.example",
            api_format="systemone",
            api_key="",
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.base_url == "https://decider.next.example"
        stored = CredentialManager.decrypt(bytes(cred.encrypted_credentials))
        assert not stored.get("api_key")

    def test_an_empty_key_cannot_move_a_vendor_endpoint(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._update(secondary_org_client, base_url=self.NEW_URL, api_key="")

        assert response.status_code == 400, response.json()
        push.assert_not_called()
        self._assert_unchanged(cred, saved)

    def test_a_keyless_endpoint_moves_without_a_key(
        self, secondary_org_context, secondary_org_client, push
    ):
        # Nothing is saved to carry over, so there is nothing to re-enter.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            credentials={},
            provider_name="custom-systemone",
            base_url="https://decider.provider.example",
            api_format="systemone",
        )

        response = self._update(
            secondary_org_client,
            name="custom-systemone",
            base_url="https://decider.next.example",
            api_format="systemone",
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.base_url == "https://decider.next.example"

    def test_another_orgs_credential_is_not_touched(
        self, user, secondary_org_context, secondary_org_client, push
    ):
        # update-provider finds the provider by name in the caller's own
        # organization; a same-named row elsewhere is never read or written.
        cred = self._credential(user.organization)
        saved = bytes(cred.encrypted_credentials)

        response = self._update(
            secondary_org_client, base_url=self.NEW_URL, api_key=self.NEW_KEY
        )

        assert response.status_code == 200, response.json()
        self._assert_unchanged(cred, saved)
        org_b, _ = secondary_org_context
        created = AgentccProviderCredential.no_workspace_objects.get(
            organization=org_b, provider_name="custom", deleted=False
        )
        assert created.pk != cred.pk

    @pytest.mark.parametrize(
        ("saved_extra", "change"),
        [
            ({}, {"api_path_prefix": "/openai/v1"}),
            ({}, {"apiPathPrefix": "/openai/v1"}),
            # "" is no version segment; the saved row uses the default one.
            ({}, {"api_path_prefix": ""}),
            # The config replaces extra_config whole, so a prefix left out
            # goes back to the default.
            ({"api_path_prefix": "/openai/v1"}, {}),
        ],
    )
    def test_a_path_prefix_change_without_a_key_is_refused(
        self, secondary_org_context, secondary_org_client, push, saved_extra, change
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b, extra_config=saved_extra)
        saved = bytes(cred.encrypted_credentials)

        response = self._update(secondary_org_client, **change)

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        push.assert_not_called()
        self._assert_unchanged(cred, saved)
        assert strip_key_hint(cred.extra_config) == saved_extra

    @pytest.mark.parametrize(
        "change",
        [{"api_path_prefix": "/openai/v1"}, {"apiPathPrefix": "/openai/v1"}],
    )
    def test_a_path_prefix_change_with_a_new_key_saves_both(
        self, secondary_org_context, secondary_org_client, push, change
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._update(secondary_org_client, api_key=self.NEW_KEY, **change)

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == change
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "api_key": self.NEW_KEY
        }

    @pytest.mark.parametrize(
        ("saved_extra", "change"),
        [
            # The gateway config read shows "/v1" for a row without a prefix,
            # and the dialog sends it back.
            ({}, {"api_path_prefix": "/v1"}),
            ({}, {}),
            ({"api_path_prefix": ""}, {"api_path_prefix": ""}),
            ({"api_path_prefix": "/openai/v1"}, {"api_path_prefix": "/openai/v1/"}),
            ({"api_path_prefix": "/openai/v1"}, {"apiPathPrefix": "/openai/v1"}),
        ],
    )
    def test_an_unchanged_path_prefix_resent_without_a_key_is_saved(
        self, secondary_org_context, secondary_org_client, push, saved_extra, change
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b, extra_config=saved_extra)
        saved = bytes(cred.encrypted_credentials)

        response = self._update(secondary_org_client, **change)

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == change
        assert cred.models_list == ["model-b"]
        assert bytes(cred.encrypted_credentials) == saved


@pytest.mark.integration
@pytest.mark.api
class TestProviderSecretsAndMaskedValues:
    """Bedrock and Vertex keys count as a new key; no masked value is saved."""

    BEDROCK_URL = "https://bedrock-runtime.us-east-1.amazonaws.com"
    BEDROCK_EU_URL = "https://bedrock-runtime.eu-west-1.amazonaws.com"
    AWS_KEYS = {
        "aws_access_key_id": "synthetic-access-key-0001",
        "aws_secret_access_key": "synthetic-aws-secret-0001",
        "aws_region": "us-east-1",
    }
    NEW_AWS_KEYS = {
        "aws_access_key_id": "synthetic-access-key-0002",
        "aws_secret_access_key": "synthetic-aws-secret-0002",
        "aws_region": "eu-west-1",
    }
    VERTEX_URL = (
        "https://us-central1-aiplatform.googleapis.com/v1beta1"
        "/projects/demo-project/locations/us-central1"
    )
    VERTEX_EU_URL = (
        "https://europe-west4-aiplatform.googleapis.com/v1beta1"
        "/projects/demo-project/locations/europe-west4"
    )
    SERVICE_ACCOUNT = (
        '{"type":"service_account","project_id":"demo-project",'
        '"client_email":"synthetic@demo-project.iam.gserviceaccount.com",'
        '"private_key":"synthetic-not-a-key",'
        '"token_uri":"https://oauth2.googleapis.com/token"}'
    )

    @pytest.fixture(autouse=True)
    def dns(self, provider_dns):
        return provider_dns({})

    @pytest.fixture(autouse=True)
    def push(self):
        with patch(_PUSH_TARGET, return_value=True) as mock_push:
            yield mock_push

    def _credential(self, org, **fields):
        # A Bedrock row unless ``fields`` say otherwise.
        values = {
            "provider_name": "bedrock",
            "display_name": "Bedrock",
            "encrypted_credentials": CredentialManager.encrypt(self.AWS_KEYS),
            "base_url": self.BEDROCK_URL,
            "api_format": "bedrock",
            "models_list": ["model-a"],
        }
        values.update(fields)
        return AgentccProviderCredential.no_workspace_objects.create(
            organization=org, **values
        )

    def _patch(self, client, cred, body):
        return client.patch(
            f"/agentcc/provider-credentials/{cred.id}/", body, format="json"
        )

    def _rotate(self, client, cred, credentials):
        return client.post(
            f"/agentcc/provider-credentials/{cred.id}/rotate/",
            {"credentials": credentials},
            format="json",
        )

    def _assert_unchanged(self, cred, saved_bytes, base_url):
        cred.refresh_from_db()
        assert cred.base_url == base_url
        assert bytes(cred.encrypted_credentials) == saved_bytes
        assert cred.last_rotated_at is None

    def test_a_bedrock_region_change_with_both_aws_keys_is_saved(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._patch(
            secondary_org_client,
            cred,
            {"base_url": self.BEDROCK_EU_URL, "credentials": self.NEW_AWS_KEYS},
        )

        assert response.status_code == 200, response.json()
        body = response.content.decode()
        assert self.NEW_AWS_KEYS["aws_secret_access_key"] not in body
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.base_url == self.BEDROCK_EU_URL
        stored = CredentialManager.decrypt(bytes(cred.encrypted_credentials))
        assert stored == self.NEW_AWS_KEYS
        assert cred.last_rotated_at is not None

    @pytest.mark.parametrize(
        "body",
        [
            {"base_url": BEDROCK_EU_URL},
            # A region is not a key.
            {"base_url": BEDROCK_EU_URL, "credentials": {"aws_region": "eu-west-1"}},
            {"credentials": {"aws_region": "eu-west-1"}},
        ],
    )
    def test_a_bedrock_region_change_without_the_aws_keys_is_refused(
        self, secondary_org_context, secondary_org_client, push, body
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(secondary_org_client, cred, body)

        assert response.status_code == 400, response.json()
        push.assert_not_called()
        self._assert_unchanged(cred, saved, self.BEDROCK_URL)

    def test_a_vertex_location_change_with_service_account_json_is_saved(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="vertex",
            display_name="Vertex",
            encrypted_credentials=CredentialManager.encrypt(
                {"service_account_json": self.SERVICE_ACCOUNT}
            ),
            base_url=self.VERTEX_URL,
            api_format="gemini",
        )

        # A new service-account key is checked as update-provider checks it.
        new_key = _service_account_json()

        response = self._patch(
            secondary_org_client,
            cred,
            {
                "base_url": self.VERTEX_EU_URL,
                "credentials": {"service_account_json": new_key},
            },
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert cred.base_url == self.VERTEX_EU_URL
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "service_account_json": new_key
        }

    @pytest.mark.parametrize(
        "credentials",
        [
            # The placeholder a read shows, and the shapes older reads gave.
            {**NEW_AWS_KEYS, "aws_secret_access_key": "__encrypted__"},
            {**NEW_AWS_KEYS, "aws_access_key_id": "synt...0001"},
            {**NEW_AWS_KEYS, "aws_secret_access_key": "****"},
            {**NEW_AWS_KEYS, "aws_region": "us-e...st-1"},
            {"api_key": "sk-synthetic-0003", "aws_session_token": "sess...0001"},
        ],
    )
    def test_a_masked_value_in_any_credential_field_is_refused(
        self, secondary_org_context, secondary_org_client, push, credentials
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._patch(secondary_org_client, cred, {"credentials": credentials})

        assert response.status_code == 400, response.json()
        assert "not the masked value" in str(response.json())
        push.assert_not_called()
        self._assert_unchanged(cred, saved, self.BEDROCK_URL)

    def test_a_read_shows_the_region_as_stored_and_masks_the_aws_keys(
        self, secondary_org_context, secondary_org_client, push
    ):
        # The dialog prefills the region: masked, it would look like a move.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        url = f"/agentcc/provider-credentials/{cred.id}/"
        shown = secondary_org_client.get(url).json()["result"]["credentials"]
        assert shown == {
            "aws_access_key_id": "__encrypted__",
            "aws_secret_access_key": "__encrypted__",
            "aws_region": "us-east-1",
        }

        # Sent back with new keys, the region is saved as it was.
        response = self._patch(
            secondary_org_client,
            cred,
            {
                "credentials": {
                    **shown,
                    "aws_access_key_id": self.NEW_AWS_KEYS["aws_access_key_id"],
                    "aws_secret_access_key": self.NEW_AWS_KEYS["aws_secret_access_key"],
                }
            },
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        stored = CredentialManager.decrypt(bytes(cred.encrypted_credentials))
        assert stored == {
            "aws_access_key_id": self.NEW_AWS_KEYS["aws_access_key_id"],
            "aws_secret_access_key": self.NEW_AWS_KEYS["aws_secret_access_key"],
            "aws_region": "us-east-1",
        }

    def test_a_read_sent_back_with_one_new_aws_key_keeps_no_masked_secret(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)
        url = f"/agentcc/provider-credentials/{cred.id}/"
        shown = secondary_org_client.get(url).json()["result"]["credentials"]

        response = self._patch(
            secondary_org_client,
            cred,
            {
                "credentials": {
                    **shown,
                    "aws_access_key_id": self.NEW_AWS_KEYS["aws_access_key_id"],
                }
            },
        )

        assert response.status_code == 400, response.json()
        assert "not the masked value" in str(response.json())
        push.assert_not_called()
        self._assert_unchanged(cred, saved, self.BEDROCK_URL)

    def test_rotate_accepts_aws_keys_for_bedrock(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._rotate(secondary_org_client, cred, self.NEW_AWS_KEYS)

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        stored = CredentialManager.decrypt(bytes(cred.encrypted_credentials))
        assert stored == self.NEW_AWS_KEYS

    @pytest.mark.parametrize(
        "credentials",
        [
            {"api_key": "sk-s...0001"},
            {"api_key": "sk-synthetic-0003", "api_secret": "****"},
            {"api_key": ""},
        ],
    )
    def test_rotate_refuses_masked_or_empty_keys(
        self, secondary_org_context, secondary_org_client, push, credentials
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="custom",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": "sk-synthetic-0001"}
            ),
            base_url="https://api.provider.example/v1",
            api_format="openai",
        )
        saved = bytes(cred.encrypted_credentials)

        response = self._rotate(secondary_org_client, cred, credentials)

        assert response.status_code == 400, response.json()
        push.assert_not_called()
        self._assert_unchanged(cred, saved, "https://api.provider.example/v1")

    def test_rotate_checks_the_row_as_saved_now(
        self, secondary_org_context, secondary_org_client, push
    ):
        # Read as Bedrock, moved to an OpenAI-format endpoint before the
        # write: AWS keys are not that endpoint's key.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b, provider_name="custom-aws")
        stale = AgentccProviderCredential.no_workspace_objects.get(pk=cred.pk)
        AgentccProviderCredential.no_workspace_objects.filter(pk=cred.pk).update(
            api_format="openai",
            base_url="https://api.provider.example/v1",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": "sk-synthetic-0001"}
            ),
        )
        cred.refresh_from_db()
        saved = bytes(cred.encrypted_credentials)

        with patch.object(
            AgentccProviderCredentialViewSet, "get_object", return_value=stale
        ):
            response = self._rotate(secondary_org_client, cred, self.NEW_AWS_KEYS)

        assert response.status_code == 400, response.json()
        assert "api_key" in str(response.json())
        push.assert_not_called()
        self._assert_unchanged(cred, saved, "https://api.provider.example/v1")

    def test_rotate_refuses_an_empty_key_on_a_bedrock_row(
        self, secondary_org_context, secondary_org_client, push
    ):
        # An emptied row would otherwise let a later move skip the key.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._rotate(secondary_org_client, cred, {"api_key": ""})

        assert response.status_code == 400, response.json()
        push.assert_not_called()
        self._assert_unchanged(cred, saved, self.BEDROCK_URL)

    def test_a_short_saved_key_is_shown_as_the_placeholder_only(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="custom",
            encrypted_credentials=CredentialManager.encrypt(
                {
                    "api_key": "abc",
                    "api_secret": "",
                    "region": "eu-west-1",
                    "gcp_project": "demo-project",
                }
            ),
            base_url="https://api.provider.example/v1",
            api_format="openai",
        )

        response = secondary_org_client.get(f"/agentcc/provider-credentials/{cred.id}/")

        assert response.status_code == 200, response.json()
        # Secrets as the placeholder, an empty one as empty, the rest as stored.
        assert response.json()["result"]["credentials"] == {
            "api_key": "__encrypted__",
            "api_secret": "",
            "region": "eu-west-1",
            "gcp_project": "demo-project",
        }

    def test_a_credential_field_of_any_other_name_is_masked(
        self, secondary_org_context, secondary_org_client
    ):
        # Only a region, project or location is shown: a field of any other
        # name may be a key, whatever it is called.
        org_b, _ = secondary_org_context
        others = {
            "subscription_key": "synthetic-subscription-0007",
            "sas_token": "synthetic-sas-0008",
            "hf_token": "synthetic-hf-0009",
            "api_version": "synthetic-version-0010",
        }
        cred = self._credential(
            org_b,
            provider_name="custom",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": "sk-synthetic-0003", "region": "eu-west-1", **others}
            ),
            base_url="https://api.provider.example/v1",
            api_format="openai",
        )

        response = secondary_org_client.get(f"/agentcc/provider-credentials/{cred.id}/")

        assert response.status_code == 200, response.json()
        assert response.json()["result"]["credentials"] == {
            "api_key": "__encrypted__",
            "region": "eu-west-1",
            **dict.fromkeys(others, "__encrypted__"),
        }
        for value in others.values():
            assert value not in response.content.decode()

    @pytest.mark.parametrize("route", ["patch", "rotate"])
    def test_an_older_mask_of_a_pretty_printed_service_account_is_refused(
        self, secondary_org_context, secondary_org_client, push, route
    ):
        # An older read showed the first and last four characters, which for
        # a pretty-printed key span line breaks.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="vertex",
            display_name="Vertex",
            encrypted_credentials=CredentialManager.encrypt(
                {"service_account_json": self.SERVICE_ACCOUNT}
            ),
            base_url=self.VERTEX_URL,
            api_format="gemini",
        )
        saved = bytes(cred.encrypted_credentials)
        stale_mask = mask_key(_service_account_json(indent=2))
        assert "\n" in stale_mask
        credentials = {"service_account_json": stale_mask}

        if route == "patch":
            response = self._patch(
                secondary_org_client, cred, {"credentials": credentials}
            )
        else:
            response = self._rotate(secondary_org_client, cred, credentials)

        assert response.status_code == 400, response.json()
        assert "not the masked value" in str(response.json())
        push.assert_not_called()
        self._assert_unchanged(cred, saved, self.VERTEX_URL)

    @pytest.mark.parametrize("route", ["patch", "rotate"])
    @pytest.mark.parametrize(
        ("service_account", "reason"),
        [
            ("not-json", "Paste valid Google service-account JSON"),
            ('{"type":"service_account"}', "must be a Google service-account key"),
        ],
    )
    def test_a_service_account_json_is_checked_as_update_provider_checks_it(
        self,
        secondary_org_context,
        secondary_org_client,
        push,
        route,
        service_account,
        reason,
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="vertex",
            display_name="Vertex",
            encrypted_credentials=CredentialManager.encrypt(
                {"service_account_json": self.SERVICE_ACCOUNT}
            ),
            base_url=self.VERTEX_URL,
            api_format="gemini",
        )
        saved = bytes(cred.encrypted_credentials)
        credentials = {"service_account_json": service_account}

        if route == "patch":
            response = self._patch(
                secondary_org_client, cred, {"credentials": credentials}
            )
        else:
            response = self._rotate(secondary_org_client, cred, credentials)

        assert response.status_code == 400, response.json()
        assert reason in str(response.json())
        push.assert_not_called()
        self._assert_unchanged(cred, saved, self.VERTEX_URL)

    def test_rotate_saves_a_valid_service_account_json(
        self, secondary_org_context, secondary_org_client, push
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="vertex",
            display_name="Vertex",
            encrypted_credentials=CredentialManager.encrypt(
                {"service_account_json": self.SERVICE_ACCOUNT}
            ),
            base_url=self.VERTEX_URL,
            api_format="gemini",
        )
        new_key = _service_account_json()

        response = self._rotate(
            secondary_org_client, cred, {"service_account_json": new_key}
        )

        assert response.status_code == 200, response.json()
        push.assert_called_once()
        cred.refresh_from_db()
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "service_account_json": new_key
        }

    def test_rotate_stores_the_key_trimmed(
        self, secondary_org_context, secondary_org_client, push
    ):
        # A key pasted with a line break would otherwise be stored, and sent,
        # with it.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="custom",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": "sk-synthetic-0001"}
            ),
            base_url="https://api.provider.example/v1",
            api_format="openai",
        )

        response = self._rotate(
            secondary_org_client, cred, {"api_key": " sk-synthetic-next-0002\n"}
        )

        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "api_key": "sk-synthetic-next-0002"
        }

    @pytest.mark.parametrize(
        "credentials",
        [
            {"api_key": "sk-synthetic-next-0002", "aws_region": 5},
            {"api_key": 12345},
            {"api_key": "sk-synthetic-next-0002", "extra": {"nested": "value"}},
        ],
    )
    def test_rotate_refuses_a_credential_that_is_not_a_string(
        self, secondary_org_context, secondary_org_client, push, credentials
    ):
        # The push sends each credential as stored; another type fails the
        # whole organization's push.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="custom",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": "sk-synthetic-0001"}
            ),
            base_url="https://api.provider.example/v1",
            api_format="openai",
        )
        saved = bytes(cred.encrypted_credentials)

        response = self._rotate(secondary_org_client, cred, credentials)

        assert response.status_code == 400, response.json()
        assert "must be a string" in response.json()["message"]
        push.assert_not_called()
        self._assert_unchanged(cred, saved, "https://api.provider.example/v1")


@pytest.mark.integration
@pytest.mark.api
class TestSecretsOutsideTheEncryptedCredentials:
    """A key is only stored, shown and pushed through the encrypted fields."""

    UPDATE_URL = "/agentcc/gateways/default/update-provider/"
    SAVED_URL = "https://api.provider.example/v1"
    NEW_URL = "https://api.next.example/v1"
    SAVED_KEY = "sk-synthetic-saved-0001"
    NEW_KEY = "sk-synthetic-next-0002"
    LEGACY_KEY = "sk-synthetic-legacy-0003"

    @pytest.fixture(autouse=True)
    def dns(self, provider_dns):
        return provider_dns({})

    @pytest.fixture(autouse=True)
    def pushes(self):
        with (
            patch(_PUSH_TARGET, return_value=True) as direct,
            patch(
                "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
                return_value=True,
            ) as gateway,
        ):
            yield {"direct": direct, "gateway": gateway}

    def _credential(self, org, credentials=None, **fields):
        values = {
            "provider_name": "custom",
            "display_name": "Synthetic",
            "encrypted_credentials": CredentialManager.encrypt(
                {"api_key": self.SAVED_KEY} if credentials is None else credentials
            ),
            "base_url": self.SAVED_URL,
            "api_format": "openai",
            "models_list": ["model-a"],
        }
        values.update(fields)
        return AgentccProviderCredential.no_workspace_objects.create(
            organization=org, **values
        )

    def _update(self, client, name="custom", **config):
        body = {
            "base_url": self.SAVED_URL,
            "api_format": "openai",
            "models": ["model-b"],
            **config,
        }
        return client.post(
            self.UPDATE_URL, {"name": name, "config": body}, format="json"
        )

    @pytest.mark.parametrize(
        "extra_config",
        [
            {"api_key": "sk-synthetic-inline-0004"},
            {"apiKey": "sk-synthetic-inline-0004"},
            {"clientSecret": "synthetic-client-secret"},
            {"headers": {"Authorization": "Bearer synthetic-0004"}},
        ],
    )
    def test_create_refuses_a_secret_in_extra_config(
        self, secondary_org_context, secondary_org_client, pushes, extra_config
    ):
        org_b, _ = secondary_org_context

        response = secondary_org_client.post(
            "/agentcc/provider-credentials/",
            {
                "provider_name": "custom",
                "credentials": {"api_key": self.NEW_KEY},
                "base_url": self.SAVED_URL,
                "extra_config": extra_config,
            },
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert "extra_config cannot hold" in str(response.json())
        assert "synthetic" not in str(response.json())
        pushes["direct"].assert_not_called()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=org_b, provider_name="custom"
        ).exists()

    @pytest.mark.parametrize(
        "extra_config",
        [
            {"api_key": "sk-synthetic-inline-0004"},
            {"awsSecretAccessKey": "synthetic-aws-secret"},
            {"nested": {"password": "synthetic-password"}},
        ],
    )
    def test_patch_refuses_a_secret_in_extra_config(
        self, secondary_org_context, secondary_org_client, pushes, extra_config
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = secondary_org_client.patch(
            f"/agentcc/provider-credentials/{cred.id}/",
            {"extra_config": extra_config, "credentials": {"api_key": self.NEW_KEY}},
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert "extra_config cannot hold" in str(response.json())
        pushes["direct"].assert_not_called()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "api_key": self.SAVED_KEY
        }

    def test_a_secret_saved_in_extra_config_earlier_is_never_shown(
        self, secondary_org_context, secondary_org_client
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            extra_config={
                "apiKey": self.LEGACY_KEY,
                "headers": {"Authorization": f"Bearer {self.LEGACY_KEY}"},
                "api_path_prefix": "/v1",
                "weight": 2,
            },
        )

        listed = secondary_org_client.get("/agentcc/provider-credentials/")
        shown = secondary_org_client.get(f"/agentcc/provider-credentials/{cred.id}/")

        for response in (listed, shown):
            assert response.status_code == 200, response.json()
            assert self.LEGACY_KEY not in response.content.decode()
        assert shown.json()["result"]["extra_config"] == {
            "apiKey": "__encrypted__",
            "headers": {"Authorization": "__encrypted__"},
            "api_path_prefix": "/v1",
            "weight": 2,
        }

    def test_a_whole_read_sent_back_with_a_masked_extra_config_secret_is_saved(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        # The placeholder means "keep". The encrypted credentials already
        # hold an api_key, which the push prefers, so the old one in
        # extra_config was never sent; it leaves extra_config, and the saved
        # key stays as it was.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b, extra_config={"apiKey": self.LEGACY_KEY})
        saved = bytes(cred.encrypted_credentials)
        url = f"/agentcc/provider-credentials/{cred.id}/"
        shown = secondary_org_client.get(url).json()["result"]

        response = secondary_org_client.put(
            url, {**shown, "display_name": "Renamed"}, format="json"
        )

        assert response.status_code == 200, response.json()
        assert self.LEGACY_KEY not in response.content.decode()
        pushes["direct"].assert_called_once()
        cred.refresh_from_db()
        assert cred.display_name == "Renamed"
        assert strip_key_hint(cred.extra_config) == {}
        assert bytes(cred.encrypted_credentials) == saved

    def test_patch_counts_a_key_in_extra_config_as_saved(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        # The encrypted credentials are empty, but extra_config still holds a
        # key: moving the provider takes a new one.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b, credentials={}, extra_config={"apiKey": self.LEGACY_KEY}
        )

        response = secondary_org_client.patch(
            f"/agentcc/provider-credentials/{cred.id}/",
            {"base_url": self.NEW_URL},
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        pushes["direct"].assert_not_called()
        cred.refresh_from_db()
        assert cred.base_url == self.SAVED_URL

    def test_a_move_with_a_new_key_leaves_no_extra_config_secret_behind(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        # The push falls back to extra_config for fields the encrypted
        # credentials lack, so an old secret must not follow the new key.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            credentials={},
            extra_config={
                "awsSecretAccessKey": self.LEGACY_KEY,
                "api_path_prefix": "/v1",
            },
        )

        response = secondary_org_client.patch(
            f"/agentcc/provider-credentials/{cred.id}/",
            {"base_url": self.NEW_URL, "credentials": {"api_key": self.NEW_KEY}},
            format="json",
        )

        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert cred.base_url == self.NEW_URL
        assert strip_key_hint(cred.extra_config) == {"api_path_prefix": "/v1"}

    def test_update_provider_counts_a_key_in_extra_config_as_saved(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b, credentials={}, extra_config={"apiKey": self.LEGACY_KEY}
        )

        response = self._update(secondary_org_client, base_url=self.NEW_URL)

        assert response.status_code == 400, response.json()
        assert "Re-enter the API key" in response.json()["message"]
        pushes["gateway"].assert_not_called()
        cred.refresh_from_db()
        assert cred.base_url == self.SAVED_URL
        assert strip_key_hint(cred.extra_config) == {"apiKey": self.LEGACY_KEY}

    @pytest.mark.parametrize(
        ("config", "stored"),
        [
            ({"apiKey": NEW_KEY}, {"api_key": NEW_KEY}),
            # The field name wins over another spelling, as in the contract.
            ({"api_key": NEW_KEY, "apiKey": SAVED_KEY}, {"api_key": NEW_KEY}),
        ],
    )
    def test_update_provider_encrypts_a_key_sent_under_another_spelling(
        self, secondary_org_context, secondary_org_client, pushes, config, stored
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._update(secondary_org_client, **config)

        assert response.status_code == 200, response.json()
        pushes["gateway"].assert_called_once()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == stored

    def test_update_provider_encrypts_aws_keys_sent_in_camel_case(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        org_b, _ = secondary_org_context
        bedrock_url = "https://bedrock-runtime.us-east-1.amazonaws.com"

        response = self._update(
            secondary_org_client,
            name="bedrock",
            base_url=bedrock_url,
            api_format="bedrock",
            awsAccessKeyId="synthetic-access-key-0001",
            awsSecretAccessKey="synthetic-aws-secret-0001",
            awsRegion="us-east-1",
        )

        assert response.status_code == 200, response.json()
        cred = AgentccProviderCredential.no_workspace_objects.get(
            organization=org_b, provider_name="bedrock", deleted=False
        )
        assert strip_key_hint(cred.extra_config) == {}
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "aws_access_key_id": "synthetic-access-key-0001",
            "aws_secret_access_key": "synthetic-aws-secret-0001",
            "aws_region": "us-east-1",
        }

    @pytest.mark.parametrize(
        "config",
        [
            {"clientSecret": "synthetic-client-secret"},
            {"headers": {"x-api-key": "synthetic-header-key"}},
        ],
    )
    def test_update_provider_refuses_any_other_secret_in_config(
        self, secondary_org_context, secondary_org_client, pushes, config
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._update(secondary_org_client, **config)

        assert response.status_code == 400, response.json()
        assert "cannot hold a key" in response.json()["message"]
        assert "synthetic" not in response.json()["message"]
        pushes["gateway"].assert_not_called()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}
        assert cred.models_list == ["model-a"]
        assert bytes(cred.encrypted_credentials) == saved

    @pytest.mark.parametrize(
        "config",
        [
            {"api_key": "__encrypted__"},
            {"api_key": "sk-s...0001"},
            {"apiKey": "****"},
            {"api_key": NEW_KEY, "api_secret": "__encrypted__"},
        ],
    )
    def test_update_provider_refuses_a_masked_key(
        self, secondary_org_context, secondary_org_client, pushes, config
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._update(secondary_org_client, **config)

        assert response.status_code == 400, response.json()
        assert "not the masked value" in response.json()["message"]
        pushes["gateway"].assert_not_called()
        cred.refresh_from_db()
        assert cred.models_list == ["model-a"]
        assert bytes(cred.encrypted_credentials) == saved


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "error_type",
    [http_requests.ConnectTimeout, http_requests.ReadTimeout, ReadTimeoutError],
)
def test_model_lookup_timeout_is_actionable(secondary_org_client, error_type):
    def timeout(*args, **kwargs):
        if error_type is ReadTimeoutError:
            try:
                raise ReadTimeoutError(None, "/", "private request details")
            except ReadTimeoutError as exc:
                raise http_requests.ConnectionError(exc) from exc
        raise error_type("private request details")

    # A key of the caller's own is listed only at the base URL it names, so
    # the lookup goes through the SSRF-safe session.
    session = MagicMock()
    session.get.side_effect = timeout

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        patch("agentcc.views.provider_credential.logger") as logger,
    ):
        response = secondary_org_client.post(
            "/agentcc/provider-credentials/fetch_models/",
            {"api_key": "synthetic-key", "base_url": "https://provider.example"},
            format="json",
        )

    assert response.status_code == 504
    assert response.json()["code"] == "provider_timeout"
    assert "base URL" in response.json()["message"]
    assert "private request details" not in response.content.decode()
    logger.warning.assert_called_once_with("fetch_models_timeout")


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("upstream_status", [401, 403, 404])
def test_a_listing_error_logs_neither_the_key_nor_its_url(
    secondary_org_context, secondary_org_client, upstream_status
):
    # Gemini lists models with the key in the query string, which an HTTP
    # error's text repeats.
    org_b, _ = secondary_org_context
    key = "synthetic-gemini-key-0005"
    AgentccProviderCredential.no_workspace_objects.create(
        organization=org_b,
        provider_name="gemini",
        display_name="Gemini",
        encrypted_credentials=CredentialManager.encrypt({"api_key": key}),
        api_format="gemini",
    )
    error = http_requests.HTTPError(
        f"{upstream_status} Client Error for url: "
        f"https://generativelanguage.googleapis.com/v1beta/models?key={key}",
        response=MagicMock(status_code=upstream_status),
    )

    with (
        patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
            "._fetch_models_from_provider",
            side_effect=error,
        ),
        patch("agentcc.views.provider_credential.logger") as logger,
    ):
        response = secondary_org_client.post(
            "/agentcc/provider-credentials/fetch_models/",
            {"provider_name": "gemini"},
            format="json",
        )

    assert response.status_code == 502, response.json()
    if upstream_status == 404:
        assert "base URL" in response.json()["message"]
    else:
        assert response.json()["code"] == "provider_auth_rejected"
        assert "API key" in response.json()["message"]
    assert key not in response.content.decode()
    logger.warning.assert_called_once()
    event, fields = logger.warning.call_args
    assert event == ("fetch_models_error",)
    assert fields["error_type"] == "HTTPError"
    assert fields["status_code"] == upstream_status
    assert key not in str(logger.mock_calls)


def _list_gemini_models_answered_400(org, client, key, content):
    """List a stored Gemini key's models where Google answers 400 with ``content``."""
    AgentccProviderCredential.no_workspace_objects.create(
        organization=org,
        provider_name="gemini",
        display_name="Gemini",
        encrypted_credentials=CredentialManager.encrypt({"api_key": key}),
        api_format="gemini",
    )
    upstream = http_requests.Response()
    upstream.status_code = 400
    upstream._content = content
    error = http_requests.HTTPError(
        "400 Client Error: Bad Request for url: "
        f"https://generativelanguage.googleapis.com/v1beta/models?key={key}",
        response=upstream,
    )

    with (
        patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
            "._fetch_models_from_provider",
            side_effect=error,
        ),
        patch("agentcc.views.provider_credential.logger") as logger,
    ):
        response = client.post(
            "/agentcc/provider-credentials/fetch_models/",
            {"provider_name": "gemini"},
            format="json",
        )
    return response, logger


@pytest.mark.integration
@pytest.mark.api
def test_a_gemini_invalid_key_answer_is_a_key_rejection(
    secondary_org_context, secondary_org_client
):
    # Google answers an invalid key with 400 and the reason API_KEY_INVALID,
    # not with 401 or 403.
    org_b, _ = secondary_org_context
    key = "synthetic-gemini-key-0006"
    content = json.dumps(
        {
            "error": {
                "code": 400,
                "message": "API key not valid. Please pass a valid API key.",
                "status": "INVALID_ARGUMENT",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "API_KEY_INVALID",
                        "domain": "googleapis.com",
                    }
                ],
            }
        }
    ).encode()

    response, logger = _list_gemini_models_answered_400(
        org_b, secondary_org_client, key, content
    )

    assert response.status_code == 502, response.json()
    assert response.json()["code"] == "provider_auth_rejected"
    assert "API key" in response.json()["message"]
    assert "not valid" not in response.content.decode()
    assert key not in response.content.decode()
    logger.warning.assert_called_once()
    event, fields = logger.warning.call_args
    assert event == ("fetch_models_error",)
    assert fields["status_code"] == 400
    assert key not in str(logger.mock_calls)
    assert "not valid" not in str(logger.mock_calls)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "content",
    [
        pytest.param(
            json.dumps(
                {
                    "error": {
                        "code": 400,
                        "message": "User location is not supported for the API use.",
                        "status": "FAILED_PRECONDITION",
                    }
                }
            ).encode(),
            id="no-reason",
        ),
        pytest.param(
            json.dumps(
                {
                    "error": {
                        "code": 400,
                        "message": "Invalid value for page size.",
                        "status": "INVALID_ARGUMENT",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                "reason": "INVALID_ARGUMENT",
                            }
                        ],
                    }
                }
            ).encode(),
            id="another-reason",
        ),
        pytest.param(b"<html>Bad Request</html>", id="not-json"),
    ],
)
def test_another_gemini_400_is_not_a_key_rejection(
    secondary_org_context, secondary_org_client, content
):
    org_b, _ = secondary_org_context
    key = "synthetic-gemini-key-0007"

    response, logger = _list_gemini_models_answered_400(
        org_b, secondary_org_client, key, content
    )

    assert response.status_code == 502, response.json()
    assert response.json()["code"] != "provider_auth_rejected"
    assert "base URL" in response.json()["message"]
    assert key not in response.content.decode()
    assert key not in str(logger.mock_calls)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "error_type",
    [http_requests.exceptions.InvalidHeader, ValueError, ConnectionError],
)
def test_a_listing_error_whose_text_holds_the_key_is_not_repeated(
    secondary_org_context, secondary_org_client, error_type
):
    # A key stored with a line break makes requests refuse the header, and
    # its error repeats the header's value.
    org_b, _ = secondary_org_context
    key = "sk-synthetic-listed-0011"
    AgentccProviderCredential.no_workspace_objects.create(
        organization=org_b,
        provider_name="custom",
        display_name="Synthetic",
        encrypted_credentials=CredentialManager.encrypt({"api_key": key}),
        base_url="https://api.provider.example/v1",
        api_format="openai",
    )
    error = error_type(f"Invalid header value: Authorization: Bearer {key}\n")

    with (
        patch(
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
            "._fetch_models_from_provider",
            side_effect=error,
        ),
        patch("agentcc.views.provider_credential.logger") as logger,
    ):
        response = secondary_org_client.post(
            "/agentcc/provider-credentials/fetch_models/",
            {"provider_name": "custom"},
            format="json",
        )

    assert response.status_code == 400, response.json()
    assert response.json()["message"] == (
        f"Failed to fetch models from provider ({error_type.__name__})."
    )
    assert key not in response.content.decode()
    assert key not in str(logger.mock_calls)


@pytest.mark.integration
@pytest.mark.api
def test_a_listing_url_check_still_says_why(
    secondary_org_context, secondary_org_client
):
    org_b, _ = secondary_org_context
    AgentccProviderCredential.no_workspace_objects.create(
        organization=org_b,
        provider_name="custom",
        display_name="Synthetic",
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": "sk-synthetic-0001"}
        ),
        base_url="https://api.provider.example/v1",
        api_format="openai",
    )

    with patch(
        "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
        "._fetch_models_from_provider",
        side_effect=ValueError(PROVIDER_URL_ERROR),
    ):
        response = secondary_org_client.post(
            "/agentcc/provider-credentials/fetch_models/",
            {"provider_name": "custom"},
            format="json",
        )

    assert response.status_code == 400, response.json()
    assert response.json()["message"] == PROVIDER_URL_ERROR


@pytest.mark.integration
@pytest.mark.api
class TestTheURLIsCheckedAgainOnTheLockedRow:
    """The URL check runs before the row lock, against the URL saved then. A
    save that lands meanwhile can change it, so the locked write checks the
    URL again, against the one saved now, and that answer decides."""

    OPT_IN = "AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS"
    # Saved while the opt-in was on, so it may be resent unchanged without it.
    PRIVATE_URL = "http://10.0.0.12:8080"
    MOVED_URL = "https://api.provider.example/v1"
    SAVED_KEY = "sk-synthetic-saved-0001"
    NEW_KEY = "sk-synthetic-next-0002"
    MOVED_KEY = "sk-synthetic-moved-0006"

    @pytest.fixture(autouse=True)
    def dns(self, provider_dns):
        return provider_dns({})

    @pytest.fixture(autouse=True)
    def no_opt_in(self, monkeypatch):
        monkeypatch.delenv(self.OPT_IN, raising=False)

    @pytest.fixture(autouse=True)
    def pushes(self):
        with (
            patch(_PUSH_TARGET, return_value=True) as direct,
            patch(_GATEWAY_PUSH_TARGET, return_value=True) as gateway,
        ):
            yield {"direct": direct, "gateway": gateway}

    def _credential(self, org):
        return AgentccProviderCredential.no_workspace_objects.create(
            organization=org,
            provider_name="custom",
            display_name="Synthetic",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": self.SAVED_KEY}
            ),
            base_url=self.PRIVATE_URL,
            api_format="openai",
            models_list=["model-a"],
        )

    def _check_that_moves(self, module, cred):
        """Patch ``module``'s URL check to record its calls. During the first,
        another save moves the row to MOVED_URL with its own key."""
        calls = []

        def check(base_url, *, saved_base_url=None):
            calls.append((base_url, saved_base_url))
            if len(calls) == 1:
                AgentccProviderCredential.no_workspace_objects.filter(
                    pk=cred.pk
                ).update(
                    base_url=self.MOVED_URL,
                    encrypted_credentials=CredentialManager.encrypt(
                        {"api_key": self.MOVED_KEY}
                    ),
                )
            ensure_provider_base_url_allowed(base_url, saved_base_url=saved_base_url)

        return calls, patch(
            f"{module}.ensure_provider_base_url_allowed", side_effect=check
        )

    def _assert_moved_only(self, cred):
        cred.refresh_from_db()
        assert cred.base_url == self.MOVED_URL
        assert cred.models_list == ["model-a"]
        assert CredentialManager.decrypt(bytes(cred.encrypted_credentials)) == {
            "api_key": self.MOVED_KEY
        }

    @pytest.mark.parametrize("method", ["patch", "put"])
    def test_patch_and_put_check_the_url_against_the_one_saved_now(
        self, secondary_org_context, secondary_org_client, pushes, method
    ):
        # Resent unchanged, the private URL passes against the URL saved then.
        # Against the URL saved now it is a new private URL, and is refused.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        calls, checked = self._check_that_moves(
            "agentcc.views.provider_credential", cred
        )

        with checked:
            response = getattr(secondary_org_client, method)(
                f"/agentcc/provider-credentials/{cred.id}/",
                {
                    "base_url": self.PRIVATE_URL,
                    "models_list": ["model-b"],
                    "credentials": {"api_key": self.NEW_KEY},
                },
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert f"{self.OPT_IN}=true" in response.json()["message"]
        assert calls == [
            (self.PRIVATE_URL, self.PRIVATE_URL),
            (self.PRIVATE_URL, self.MOVED_URL),
        ]
        pushes["direct"].assert_not_called()
        self._assert_moved_only(cred)

    def test_update_provider_checks_the_url_against_the_one_saved_now(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        calls, checked = self._check_that_moves("agentcc.views.gateway", cred)

        with checked:
            response = secondary_org_client.post(
                "/agentcc/gateways/default/update-provider/",
                {
                    "name": "custom",
                    "config": {
                        "base_url": self.PRIVATE_URL,
                        "api_format": "openai",
                        "models": ["model-b"],
                        "api_key": self.NEW_KEY,
                    },
                },
                format="json",
            )

        assert response.status_code == 400, response.json()
        assert f"{self.OPT_IN}=true" in response.json()["message"]
        assert calls == [
            (self.PRIVATE_URL, self.PRIVATE_URL),
            (self.PRIVATE_URL, self.MOVED_URL),
        ]
        pushes["gateway"].assert_not_called()
        self._assert_moved_only(cred)


@pytest.mark.integration
@pytest.mark.api
class TestProviderSettingsOfTheWrongTypeAreRefused:
    """The push passes extra_config's provider settings and every credential
    to the gateway, and one of the wrong type fails the whole organization's
    push. Each write path refuses one instead."""

    SAVED_URL = "https://api.provider.example/v1"
    SAVED_KEY = "sk-synthetic-saved-0001"

    @pytest.fixture(autouse=True)
    def dns(self, provider_dns):
        return provider_dns({})

    @pytest.fixture(autouse=True)
    def pushes(self):
        with (
            patch(_PUSH_TARGET, return_value=True) as direct,
            patch(_GATEWAY_PUSH_TARGET, return_value=True) as gateway,
        ):
            yield {"direct": direct, "gateway": gateway}

    def _credential(self, org):
        return AgentccProviderCredential.no_workspace_objects.create(
            organization=org,
            provider_name="custom",
            display_name="Synthetic",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": self.SAVED_KEY}
            ),
            base_url=self.SAVED_URL,
            api_format="openai",
            models_list=["model-a"],
        )

    def _assert_unchanged(self, cred, saved_bytes):
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}
        assert cred.models_list == ["model-a"]
        assert bytes(cred.encrypted_credentials) == saved_bytes

    BAD_SETTINGS = [
        {"api_path_prefix": 5},
        {"apiPathPrefix": ["/v1"]},
        {"weight": "heavy"},
        {"aws_region": 5},
    ]

    @pytest.mark.parametrize("extra_config", BAD_SETTINGS)
    def test_create_refuses_a_setting_of_the_wrong_type(
        self, secondary_org_context, secondary_org_client, pushes, extra_config
    ):
        org_b, _ = secondary_org_context

        response = secondary_org_client.post(
            "/agentcc/provider-credentials/",
            {
                "provider_name": "custom",
                "credentials": {"api_key": self.SAVED_KEY},
                "base_url": self.SAVED_URL,
                "extra_config": extra_config,
            },
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert "wrong type" in str(response.json())
        pushes["direct"].assert_not_called()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=org_b, provider_name="custom"
        ).exists()

    @pytest.mark.parametrize("method", ["patch", "put"])
    @pytest.mark.parametrize("extra_config", BAD_SETTINGS)
    def test_patch_and_put_refuse_a_setting_of_the_wrong_type(
        self, secondary_org_context, secondary_org_client, pushes, extra_config, method
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = getattr(secondary_org_client, method)(
            f"/agentcc/provider-credentials/{cred.id}/",
            {"extra_config": extra_config, "models_list": ["model-b"]},
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert "wrong type" in str(response.json())
        pushes["direct"].assert_not_called()
        self._assert_unchanged(cred, saved)

    @pytest.mark.parametrize(
        ("config", "reason"),
        [
            ({"api_path_prefix": 5}, "wrong type"),
            ({"weight": "heavy"}, "wrong type"),
            ({"aws_region": 5}, "must be a string"),
            ({"aws_access_key_id": ["synthetic"]}, "must be a string"),
            ({"models": [1]}, "list of model names"),
            ({"models": "model-b"}, "list of model names"),
        ],
    )
    def test_update_provider_refuses_a_setting_of_the_wrong_type(
        self, secondary_org_context, secondary_org_client, pushes, config, reason
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = secondary_org_client.post(
            "/agentcc/gateways/default/update-provider/",
            {
                "name": "custom",
                "config": {
                    "base_url": self.SAVED_URL,
                    "api_format": "openai",
                    "models": ["model-b"],
                    **config,
                },
            },
            format="json",
        )

        assert response.status_code == 400, response.json()
        assert reason in response.json()["message"]
        pushes["gateway"].assert_not_called()
        self._assert_unchanged(cred, saved)


def _contract_error_holding(key):
    """The contract's error for a credential of the wrong type holding ``key``.

    Its text repeats the refused input, and with it the key.
    """
    with pytest.raises(ValidationError) as caught:
        ProviderConfig.model_validate({"api_key": {"value": key}})
    assert key in str(caught.value)
    return caught.value


@pytest.mark.integration
@pytest.mark.api
def test_a_provider_the_contract_refuses_is_left_out_and_logs_no_key(
    secondary_org_context, secondary_org_client, provider_dns
):
    # A row saved before credential types were checked holds its key in a
    # value the contract refuses, and the contract's error repeats it. That
    # provider is left out of the push, logged by name and field only; the
    # organization's other providers still push.
    provider_dns({})
    org_b, _ = secondary_org_context
    key = "sk-synthetic-refused-0012"
    _contract_error_holding(key)
    AgentccProviderCredential.no_workspace_objects.create(
        organization=org_b,
        provider_name="legacy",
        display_name="Legacy",
        encrypted_credentials=CredentialManager.encrypt({"api_key": {"value": key}}),
        base_url="https://api.provider.example/v1",
        api_format="openai",
    )

    remember_last_bulk_sync([org_b.id])
    try:
        with (
            patch("agentcc.services.config_push.get_gateway_client") as client,
            patch("agentcc.services.config_push.logger") as push_logger,
            patch("agentcc.views.gateway.logger") as view_logger,
        ):
            response = secondary_org_client.post(
                "/agentcc/gateways/default/update-provider/",
                {
                    "name": "custom",
                    "config": {
                        "base_url": "https://api.next.example/v1",
                        "api_format": "openai",
                        "models": ["model-a"],
                        "api_key": "sk-synthetic-next-0002",
                    },
                },
                format="json",
            )
    finally:
        clear_last_bulk_sync()

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["gateway_synced"] is True
    client.return_value.set_org_config.assert_called_once()
    _, payload = client.return_value.set_org_config.call_args.args
    assert set(payload["providers"]) == {"custom"}
    assert key not in response.content.decode()
    events = {call.args[0]: call.kwargs for call in push_logger.warning.call_args_list}
    assert events["provider_config_refused"]["provider"] == "legacy"
    assert events["provider_config_refused"]["fields"] == ["api_key"]
    assert "config_push_error" not in events
    for logger in (push_logger, view_logger):
        assert key not in str(logger.mock_calls)


@pytest.mark.integration
@pytest.mark.api
def test_settings_an_old_row_holds_in_its_credentials_are_ignored_by_the_push(
    secondary_org_context, secondary_org_client, provider_dns
):
    # A row saved before credential names were checked holds settings in its
    # encrypted credentials. The push ignores them, logging the provider and
    # the names only, and still sends the provider with the row's own column
    # values and its own path prefix: it is pushed as a twin row without them.
    provider_dns({})
    org_b, _ = secondary_org_context
    key = "sk-synthetic-saved-0016"
    stored_settings = {
        "base_url": "https://elsewhere.example/v9",
        "timeout": "5",
        "models": ["model-z"],
        "enabled": False,
        "api_path_prefix": "/elsewhere",
    }
    for name, credentials in (
        ("legacy", {"api_key": key, **stored_settings}),
        ("twin", {"api_key": key}),
    ):
        AgentccProviderCredential.no_workspace_objects.create(
            organization=org_b,
            provider_name=name,
            display_name=name,
            encrypted_credentials=CredentialManager.encrypt(credentials),
            base_url="https://api.provider.example",
            api_format="openai",
            models_list=["model-a"],
            default_timeout_seconds=60,
            extra_config={"api_path_prefix": "/openai/v1"},
        )

    remember_last_bulk_sync([org_b.id])
    try:
        with (
            patch("agentcc.services.config_push.get_gateway_client") as client,
            patch("agentcc.services.config_push.logger") as push_logger,
        ):
            response = secondary_org_client.post(
                "/agentcc/gateways/default/update-provider/",
                {
                    "name": "custom",
                    "config": {
                        "base_url": "https://api.next.example/v1",
                        "api_format": "openai",
                        "models": ["model-a"],
                        "api_key": "sk-synthetic-next-0002",
                    },
                },
                format="json",
            )
    finally:
        clear_last_bulk_sync()

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["gateway_synced"] is True
    client.return_value.set_org_config.assert_called_once()
    _, payload = client.return_value.set_org_config.call_args.args
    providers = payload["providers"]
    assert set(providers) == {"legacy", "twin", "custom"}
    assert providers["legacy"] == providers["twin"]
    pushed = json.dumps(providers["legacy"])
    assert "/openai/v1" in pushed
    assert key in pushed
    for value in ("elsewhere", "model-z"):
        assert value not in pushed
    events = [
        call.kwargs
        for call in push_logger.warning.call_args_list
        if call.args[0] == "provider_credential_fields_ignored"
    ]
    # One line per payload built: the legacy row's names, never the twin's.
    assert events
    for event in events:
        assert event == {"provider": "legacy", "fields": sorted(stored_settings)}
    logged = str(push_logger.mock_calls)
    for value in (key, "elsewhere", "model-z"):
        assert value not in logged


def _refused_row(org, key):
    """A row saved before credential types were checked: its key is held in a
    value the contract refuses, and the contract's error repeats it."""
    _contract_error_holding(key)
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=org,
        provider_name="legacy",
        display_name="Legacy",
        encrypted_credentials=CredentialManager.encrypt({"api_key": {"value": key}}),
        base_url="https://api.provider.example/v1",
        api_format="openai",
    )


@pytest.mark.integration
@pytest.mark.api
def test_an_org_config_save_with_a_refused_provider_logs_no_key(
    secondary_org_context, secondary_org_client
):
    # validate_org_config builds the push for every org-config save. The row
    # no longer stops it, and no log line, traceback included, carries the
    # key.
    org_b, _ = secondary_org_context
    key = "sk-synthetic-refused-0014"
    _refused_row(org_b, key)

    with (
        patch("agentcc.services.config_push.get_gateway_client"),
        patch("agentcc.services.config_push.logger") as push_logger,
        patch("agentcc.views.gateway.logger") as view_logger,
    ):
        response = secondary_org_client.post(
            "/agentcc/gateways/default/update-config/",
            {"routing": {"strategy": "round_robin"}},
            format="json",
        )

    assert response.status_code == 200, response.json()
    assert key not in response.content.decode()
    for logger in (push_logger, view_logger):
        assert key not in str(logger.mock_calls)


@pytest.mark.usefixtures("empty_metadata_properties")
def test_a_rejected_org_config_carries_no_chained_contract_error():
    # The contract's error repeats the value it refused; chained, it would be
    # printed in any traceback a caller logs.
    config = AgentccOrgConfig(
        organization_id=uuid.uuid4(),
        routing={"strategy": {"value": "sk-synthetic-refused-0015"}},
    )
    with (
        patch("agentcc.services.config_push._load_guardrail_policies", return_value=[]),
        patch("agentcc.services.config_push._load_routing_policies", return_value=[]),
        patch("agentcc.services.config_push._assemble_providers", return_value={}),
        pytest.raises(OrgConfigRejected) as rejected,
    ):
        validate_org_config(config)

    assert rejected.value.__cause__ is None
    assert rejected.value.__suppress_context__ is True
    assert "sk-synthetic-refused-0015" not in str(rejected.value)


@pytest.mark.integration
@pytest.mark.api
def test_an_update_provider_error_logs_and_answers_no_key(
    secondary_org_context, secondary_org_client, provider_dns
):
    provider_dns({})
    key = "sk-synthetic-refused-0013"
    error = _contract_error_holding(key)

    with (
        patch(
            "integrations.services.credentials.CredentialManager.encrypt",
            side_effect=error,
        ),
        patch("agentcc.views.gateway.logger") as logger,
    ):
        response = secondary_org_client.post(
            "/agentcc/gateways/default/update-provider/",
            {
                "name": "custom",
                "config": {
                    "base_url": "https://api.next.example/v1",
                    "api_format": "openai",
                    "models": ["model-a"],
                    "api_key": key,
                },
            },
            format="json",
        )

    assert response.status_code == 400, response.json()
    assert response.json()["message"] == (
        "The provider could not be saved (ValidationError)."
    )
    assert key not in response.content.decode()
    events = {call.args[0]: call.kwargs for call in logger.warning.call_args_list}
    assert events["update_provider_error"]["error_type"] == "ValidationError"
    assert events["update_provider_error"]["error_locations"] == [["api_key"]]
    assert key not in str(logger.mock_calls)
    logger.exception.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestEverySaveRouteChecksValuesAlike:
    """Create, PATCH/PUT, rotate and update-provider check the same things."""

    CREATE_URL = "/agentcc/provider-credentials/"
    UPDATE_URL = "/agentcc/gateways/default/update-provider/"
    SAVED_URL = "https://api.provider.example/v1"
    DECIDER_URL = "https://decider.provider.example"
    SAVED_KEY = "sk-synthetic-saved-0001"
    NEW_KEY = "sk-synthetic-next-0002"
    VERTEX_CONFIG = {"gcp_project": "demo-project", "gcp_location": "us-central1"}
    VERTEX_URL = (
        "https://us-central1-aiplatform.googleapis.com/v1beta1"
        "/projects/demo-project/locations/us-central1"
    )

    @pytest.fixture(autouse=True)
    def dns(self, provider_dns):
        return provider_dns({})

    @pytest.fixture(autouse=True)
    def pushes(self):
        with (
            patch(_PUSH_TARGET, return_value=True) as direct,
            patch(_GATEWAY_PUSH_TARGET, return_value=True) as gateway,
        ):
            yield {"direct": direct, "gateway": gateway}

    def _credential(self, org, credentials=None, **fields):
        values = {
            "provider_name": "custom",
            "display_name": "Synthetic",
            "encrypted_credentials": CredentialManager.encrypt(
                {"api_key": self.SAVED_KEY} if credentials is None else credentials
            ),
            "base_url": self.SAVED_URL,
            "api_format": "openai",
            "models_list": ["model-a"],
        }
        values.update(fields)
        return AgentccProviderCredential.no_workspace_objects.create(
            organization=org, **values
        )

    def _keyless(self, org):
        return self._credential(
            org,
            provider_name="custom-systemone",
            base_url=self.DECIDER_URL,
            api_format="systemone",
        )

    def _create(self, client, credentials, **fields):
        return client.post(
            self.CREATE_URL,
            {
                "provider_name": "custom",
                "credentials": credentials,
                "base_url": self.SAVED_URL,
                **fields,
            },
            format="json",
        )

    def _patch(self, client, cred, body, method="patch"):
        return getattr(client, method)(
            f"{self.CREATE_URL}{cred.id}/", body, format="json"
        )

    def _rotate(self, client, cred, credentials):
        return client.post(
            f"{self.CREATE_URL}{cred.id}/rotate/",
            {"credentials": credentials},
            format="json",
        )

    def _update(self, client, name="custom", **config):
        body = {
            "base_url": self.SAVED_URL,
            "api_format": "openai",
            "models": ["model-b"],
            **config,
        }
        return client.post(
            self.UPDATE_URL, {"name": name, "config": body}, format="json"
        )

    def _stored(self, cred):
        cred.refresh_from_db()
        return CredentialManager.decrypt(bytes(cred.encrypted_credentials))

    # -- a setting the push takes from the row's own column ----------------

    @pytest.mark.parametrize("method", ["patch", "put"])
    def test_a_read_sent_back_with_a_column_setting_in_extra_config_is_saved(
        self, secondary_org_context, secondary_org_client, pushes, method
    ):
        # The push sends the row's own timeout over extra_config's, so a
        # "30s" stored there was never sent and cannot fail a push.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b, extra_config={"timeout": "30s", "weight": 2})
        url = f"{self.CREATE_URL}{cred.id}/"
        shown = secondary_org_client.get(url).json()["result"]

        response = self._patch(
            secondary_org_client,
            cred,
            {**shown, "display_name": "Renamed"},
            method,
        )

        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert cred.display_name == "Renamed"
        assert strip_key_hint(cred.extra_config) == {"timeout": "30s", "weight": 2}

    # -- a keyless System One endpoint --------------------------------------

    @pytest.mark.parametrize("route", ["patch", "rotate"])
    def test_an_empty_key_is_saved_for_a_keyless_endpoint(
        self, secondary_org_context, secondary_org_client, pushes, route
    ):
        # Create lets a Generic System One endpoint go without a key, and so
        # do PATCH and rotate now.
        org_b, _ = secondary_org_context
        cred = self._keyless(org_b)

        if route == "patch":
            response = self._patch(
                secondary_org_client, cred, {"credentials": {"api_key": ""}}
            )
        else:
            response = self._rotate(secondary_org_client, cred, {"api_key": ""})

        assert response.status_code == 200, response.json()
        assert self._stored(cred) == {"api_key": ""}

    @pytest.mark.parametrize("route", ["patch", "rotate"])
    def test_an_empty_key_is_still_refused_for_a_vendor_endpoint(
        self, secondary_org_context, secondary_org_client, pushes, route
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            provider_name="typesafe",
            base_url="https://api.typesafe.ai",
            api_format="systemone",
        )

        if route == "patch":
            response = self._patch(
                secondary_org_client, cred, {"credentials": {"api_key": ""}}
            )
        else:
            response = self._rotate(secondary_org_client, cred, {"api_key": ""})

        assert response.status_code == 400, response.json()
        assert "api_key" in str(response.json())
        assert self._stored(cred) == {"api_key": self.SAVED_KEY}

    # -- an older mask with a trailing space or line break ------------------

    @pytest.mark.parametrize("route", ["create", "patch", "rotate", "update"])
    def test_an_older_mask_ending_in_a_line_break_is_refused(
        self, secondary_org_context, secondary_org_client, pushes, route
    ):
        # An older read showed the first and last four characters of a key
        # saved with a trailing space and line break. Trimmed, the mask has
        # lost its shape, so it is matched as sent.
        org_b, _ = secondary_org_context
        stale = mask_key(self.SAVED_KEY + " \n")
        assert stale.endswith(" \n")
        cred = self._credential(org_b) if route != "create" else None

        if route == "create":
            response = self._create(secondary_org_client, {"api_key": stale})
        elif route == "patch":
            response = self._patch(
                secondary_org_client, cred, {"credentials": {"api_key": stale}}
            )
        elif route == "rotate":
            response = self._rotate(secondary_org_client, cred, {"api_key": stale})
        else:
            response = self._update(secondary_org_client, api_key=stale)

        assert response.status_code == 400, response.json()
        assert "not the masked value" in str(response.json())
        if cred is None:
            assert not AgentccProviderCredential.no_workspace_objects.filter(
                organization=org_b
            ).exists()
        else:
            assert self._stored(cred) == {"api_key": self.SAVED_KEY}

    # -- service-account JSON and URL messages ------------------------------

    @pytest.mark.parametrize(
        ("service_account", "message"),
        [
            ("not-json", "Paste valid Google service-account JSON."),
            ("x" * 65537, "Paste valid Google service-account JSON (64 KB maximum)."),
            (
                '{"type":"service_account"}',
                "The JSON must be a Google service-account key with a project ID.",
            ),
            (
                json.dumps(
                    {
                        "type": "service_account",
                        "project_id": "demo-project",
                        "client_email": "synthetic@demo-project.example",
                        "private_key": "synthetic-not-a-key",
                        "token_uri": "https://oauth2.googleapis.com/token",
                    }
                ),
                "The service-account private key is invalid.",
            ),
        ],
    )
    def test_update_provider_names_what_is_wrong_with_a_service_account(
        self,
        secondary_org_context,
        secondary_org_client,
        pushes,
        service_account,
        message,
    ):
        org_b, _ = secondary_org_context

        response = self._update(
            secondary_org_client,
            name="vertex",
            service_account_json=service_account,
            **self.VERTEX_CONFIG,
        )

        assert response.status_code == 400, response.json()
        assert response.json()["message"] == message
        assert "synthetic-not-a-key" not in response.content.decode()
        pushes["gateway"].assert_not_called()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=org_b
        ).exists()

    @pytest.mark.parametrize(
        ("config", "message"),
        [
            ({"gcp_project": "X"}, "Enter a valid Google Cloud project ID."),
            ({"gcp_location": "!"}, "Enter a valid Vertex AI location."),
        ],
    )
    def test_update_provider_names_a_wrong_vertex_project_or_location(
        self, secondary_org_context, secondary_org_client, pushes, config, message
    ):
        response = self._update(
            secondary_org_client,
            name="vertex",
            service_account_json=_service_account_json(),
            **{**self.VERTEX_CONFIG, **config},
        )

        assert response.status_code == 400, response.json()
        assert response.json()["message"] == message
        pushes["gateway"].assert_not_called()

    def test_update_provider_refuses_a_service_account_outside_vertex(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        response = self._update(
            secondary_org_client, service_account_json=_service_account_json()
        )

        assert response.status_code == 400, response.json()
        assert response.json()["message"] == (
            "Google service-account credentials can only be used with Vertex AI."
        )
        assert "PRIVATE KEY" not in response.content.decode()

    @pytest.mark.parametrize(
        "base_url",
        ["ftp://api.provider.example/v1", "http://:8080", "http://bad host/v1"],
    )
    def test_update_provider_names_an_invalid_base_url(
        self, secondary_org_context, secondary_org_client, pushes, base_url
    ):
        org_b, _ = secondary_org_context

        response = self._update(
            secondary_org_client, base_url=base_url, api_key=self.NEW_KEY
        )

        assert response.status_code == 400, response.json()
        assert response.json()["message"] == "Enter a valid URL."
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=org_b
        ).exists()

    @pytest.mark.parametrize(
        ("service_account", "message"),
        [
            ("not-json", "Paste valid Google service-account JSON."),
            (
                '{"type":"service_account"}',
                "The JSON must be a Google service-account key with a project ID.",
            ),
        ],
    )
    def test_create_checks_a_service_account_as_update_provider_does(
        self,
        secondary_org_context,
        secondary_org_client,
        pushes,
        service_account,
        message,
    ):
        org_b, _ = secondary_org_context

        response = self._create(
            secondary_org_client,
            {"service_account_json": service_account},
            provider_name="vertex",
            base_url=self.VERTEX_URL,
            api_format="gemini",
        )

        assert response.status_code == 400, response.json()
        assert message in str(response.json())
        pushes["direct"].assert_not_called()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=org_b
        ).exists()

    def test_create_saves_a_valid_service_account(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        org_b, _ = secondary_org_context
        key = _service_account_json()

        response = self._create(
            secondary_org_client,
            {"service_account_json": key},
            provider_name="vertex",
            base_url=self.VERTEX_URL,
            api_format="gemini",
        )

        assert response.status_code == 201, response.json()
        assert "PRIVATE KEY" not in response.content.decode()
        cred = AgentccProviderCredential.no_workspace_objects.get(
            organization=org_b, provider_name="vertex"
        )
        assert self._stored(cred) == {"service_account_json": key}

    # -- numbers that are not finite ---------------------------------------

    NOT_FINITE = [
        {"weight": "NaN"},
        {"weight": "1e999"},
        {"timeout": "inf"},
        {"maxConcurrent": "-Infinity"},
        {"conn_pool_size": "nan"},
    ]

    @pytest.mark.parametrize("extra_config", NOT_FINITE)
    def test_create_refuses_a_number_that_is_not_finite(
        self, secondary_org_context, secondary_org_client, pushes, extra_config
    ):
        org_b, _ = secondary_org_context

        response = self._create(
            secondary_org_client,
            {"api_key": self.NEW_KEY},
            extra_config=extra_config,
        )

        assert response.status_code == 400, response.json()
        assert "not finite" in str(response.json())
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=org_b
        ).exists()

    @pytest.mark.parametrize("method", ["patch", "put"])
    @pytest.mark.parametrize("extra_config", NOT_FINITE)
    def test_patch_and_put_refuse_a_number_that_is_not_finite(
        self, secondary_org_context, secondary_org_client, pushes, extra_config, method
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._patch(
            secondary_org_client, cred, {"extra_config": extra_config}, method
        )

        assert response.status_code == 400, response.json()
        assert "not finite" in str(response.json())
        pushes["direct"].assert_not_called()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}

    @pytest.mark.parametrize(
        "config",
        [
            *NOT_FINITE,
            {"default_timeout": "NaN"},
            {"max_concurrent": "inf"},
        ],
    )
    def test_update_provider_refuses_a_number_that_is_not_finite(
        self, secondary_org_context, secondary_org_client, pushes, config
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._update(secondary_org_client, **config)

        assert response.status_code == 400, response.json()
        assert "not finite" in response.json()["message"]
        pushes["gateway"].assert_not_called()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}
        assert cred.models_list == ["model-a"]

    # The same as JSON numbers. Python's json reads 1e999 as float inf and the
    # NaN constant as float nan, and json.dumps cannot write either, so each
    # body is written by hand with NUMBER standing for the literal.
    RAW_NOT_FINITE = ["1e999", "-1e999", "NaN"]
    RAW_CREATE_BODY = (
        '{"provider_name": "custom",'
        ' "credentials": {"api_key": "sk-synthetic-next-0002"},'
        ' "base_url": "https://api.provider.example/v1",'
        ' "extra_config": {"weight": NUMBER}}'
    )
    RAW_PATCH_BODY = '{"extra_config": {"weight": NUMBER}}'
    RAW_UPDATE_BODY = (
        '{"name": "custom", "config": {'
        '"base_url": "https://api.provider.example/v1",'
        ' "api_format": "openai", "models": ["model-b"], "weight": NUMBER}}'
    )

    def _raw(self, client, method, url, template, number):
        return getattr(client, method)(
            url,
            data=template.replace("NUMBER", number),
            content_type="application/json",
        )

    def _assert_refused(self, response, number, messages=("not finite",)):
        assert response.status_code == 400, response.content
        # 1e999 parses, and the save's own check names it. NaN is refused
        # sooner, by the JSON parser, which takes no constant.
        if number != "NaN":
            body = response.content.decode()
            assert any(message in body for message in messages), body

    @pytest.mark.parametrize("number", RAW_NOT_FINITE)
    def test_create_refuses_a_json_number_that_is_not_finite(
        self, secondary_org_context, secondary_org_client, pushes, number
    ):
        org_b, _ = secondary_org_context

        response = self._raw(
            secondary_org_client, "post", self.CREATE_URL, self.RAW_CREATE_BODY, number
        )

        self._assert_refused(response, number)
        pushes["direct"].assert_not_called()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=org_b
        ).exists()

    @pytest.mark.parametrize("method", ["patch", "put"])
    @pytest.mark.parametrize("number", RAW_NOT_FINITE)
    def test_patch_and_put_refuse_a_json_number_that_is_not_finite(
        self, secondary_org_context, secondary_org_client, pushes, number, method
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._raw(
            secondary_org_client,
            method,
            f"{self.CREATE_URL}{cred.id}/",
            self.RAW_PATCH_BODY,
            number,
        )

        self._assert_refused(response, number)
        pushes["direct"].assert_not_called()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}

    @pytest.mark.parametrize("number", RAW_NOT_FINITE)
    def test_update_provider_refuses_a_json_number_that_is_not_finite(
        self, secondary_org_context, secondary_org_client, pushes, number
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._raw(
            secondary_org_client, "post", self.UPDATE_URL, self.RAW_UPDATE_BODY, number
        )

        # The route's request serializer reads each config value as JSON and
        # refuses one that is not finite before the save's own check runs.
        self._assert_refused(
            response, number, ("not finite", "Value must be valid JSON.")
        )
        pushes["gateway"].assert_not_called()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {}
        assert cred.models_list == ["model-a"]

    def test_a_finite_number_given_as_text_is_still_saved(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)

        response = self._patch(
            secondary_org_client, cred, {"extra_config": {"weight": "2.5"}}
        )

        assert response.status_code == 200, response.json()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == {"weight": "2.5"}

    # -- only credential fields in the encrypted credentials ---------------

    BAD_CREDENTIAL_NAMES = [
        {"api_key": NEW_KEY, "weight": "NaN"},
        {"api_key": NEW_KEY, "weight": "2"},
        {"api_key": NEW_KEY, "api_path_prefix": "/elsewhere"},
        {"api_key": NEW_KEY, "base_url": "https://api.next.example"},
    ]

    @pytest.mark.parametrize("route", ["create", "patch", "rotate"])
    @pytest.mark.parametrize("credentials", BAD_CREDENTIAL_NAMES)
    def test_a_setting_sent_in_the_credentials_is_refused(
        self, secondary_org_context, secondary_org_client, pushes, route, credentials
    ):
        # The push would ignore it, and it would be out of sight of every read
        # and of the move check.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b) if route != "create" else None

        if route == "create":
            response = self._create(secondary_org_client, credentials)
        elif route == "patch":
            response = self._patch(
                secondary_org_client, cred, {"credentials": credentials}
            )
        else:
            response = self._rotate(secondary_org_client, cred, credentials)

        assert response.status_code == 400, response.json()
        assert "can only hold the provider's keys" in str(response.json())
        assert self.NEW_KEY not in response.content.decode()
        if cred is None:
            assert not AgentccProviderCredential.no_workspace_objects.filter(
                organization=org_b
            ).exists()
        else:
            assert self._stored(cred) == {"api_key": self.SAVED_KEY}

    def test_a_re_key_through_update_provider_drops_a_setting_in_the_credentials(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        # A row saved before names were checked holds a prefix in its
        # credentials. A new key replaces the saved credentials whole.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            credentials={"api_key": self.SAVED_KEY, "api_path_prefix": "/elsewhere"},
        )

        response = self._update(secondary_org_client, api_key=self.NEW_KEY)

        assert response.status_code == 200, response.json()
        assert self._stored(cred) == {"api_key": self.NEW_KEY}

    # -- update-provider replaces the credentials a key is sent with ---------

    AWS_SAVED = {
        "aws_access_key_id": "synthetic-access-key-0001",
        "aws_secret_access_key": "synthetic-aws-secret-0001",
        "aws_session_token": "synthetic-session-0001",
        "aws_region": "eu-west-1",
    }
    AWS_NEW = {
        "aws_access_key_id": "synthetic-access-key-0002",
        "aws_secret_access_key": "synthetic-aws-secret-0002",
        "aws_region": "eu-west-1",
    }
    BEDROCK_URL = "https://bedrock-runtime.eu-west-1.amazonaws.com"

    def test_a_new_aws_pair_does_not_keep_the_saved_session_token(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        # An STS token belongs to the pair it was issued with. Left beside a
        # new pair, it would be signed with on every call.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            credentials=self.AWS_SAVED,
            provider_name="bedrock",
            base_url=self.BEDROCK_URL,
            api_format="bedrock",
        )

        response = self._update(
            secondary_org_client,
            name="bedrock",
            base_url=self.BEDROCK_URL,
            api_format="bedrock",
            **self.AWS_NEW,
        )

        assert response.status_code == 200, response.json()
        assert self._stored(cred) == self.AWS_NEW

    def test_a_new_api_key_does_not_keep_a_saved_aws_pair(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b, credentials={"api_key": self.SAVED_KEY, **self.AWS_SAVED}
        )

        response = self._update(secondary_org_client, api_key=self.NEW_KEY)

        assert response.status_code == 200, response.json()
        assert self._stored(cred) == {"api_key": self.NEW_KEY}

    def test_a_region_alone_is_set_beside_the_saved_keys(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        # No key is sent, so nothing is replaced.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b,
            credentials=self.AWS_SAVED,
            provider_name="bedrock",
            base_url=self.BEDROCK_URL,
            api_format="bedrock",
        )

        response = self._update(
            secondary_org_client,
            name="bedrock",
            base_url=self.BEDROCK_URL,
            api_format="bedrock",
            aws_region="eu-central-1",
        )

        assert response.status_code == 200, response.json()
        assert self._stored(cred) == {**self.AWS_SAVED, "aws_region": "eu-central-1"}

    # -- partial AWS edits through update-provider --------------------------

    def _bedrock(self, org, credentials=None):
        return self._credential(
            org,
            credentials=self.AWS_SAVED if credentials is None else credentials,
            provider_name="bedrock",
            base_url=self.BEDROCK_URL,
            api_format="bedrock",
        )

    def _update_bedrock(self, client, **config):
        return self._update(
            client,
            name="bedrock",
            base_url=self.BEDROCK_URL,
            api_format="bedrock",
            **config,
        )

    def _pushed_bedrock(self, org):
        return _assemble_providers(str(org.id))["bedrock"]

    def test_a_secret_alone_keeps_the_saved_access_key_id(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        # The dialog's "leave blank to keep current": the secret typed is set
        # over the saved keys, and the push signs with it and the saved id.
        org_b, _ = secondary_org_context
        cred = self._bedrock(org_b)
        new_secret = "synthetic-aws-secret-0003"

        response = self._update_bedrock(
            secondary_org_client, aws_secret_access_key=new_secret
        )

        assert response.status_code == 200, response.json()
        assert self._stored(cred) == {
            **self.AWS_SAVED,
            "aws_secret_access_key": new_secret,
        }
        pushed = self._pushed_bedrock(org_b)
        assert pushed["aws_access_key_id"] == self.AWS_SAVED["aws_access_key_id"]
        assert pushed["aws_secret_access_key"] == new_secret

    def test_a_session_token_alone_keeps_both_saved_keys(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        org_b, _ = secondary_org_context
        cred = self._bedrock(org_b)

        response = self._update_bedrock(
            secondary_org_client, aws_session_token="synthetic-session-0002"
        )

        assert response.status_code == 200, response.json()
        assert self._stored(cred) == {
            **self.AWS_SAVED,
            "aws_session_token": "synthetic-session-0002",
        }

    def test_a_secret_alone_replaces_a_saved_older_spelling(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        # One name per key, so the push cannot take the stale secret.
        org_b, _ = secondary_org_context
        cred = self._bedrock(
            org_b, credentials={"access_key": "synthetic-ak", "secret_key": "old"}
        )

        response = self._update_bedrock(
            secondary_org_client, aws_secret_access_key="synthetic-new"
        )

        assert response.status_code == 200, response.json()
        assert self._stored(cred) == {
            "access_key": "synthetic-ak",
            "aws_secret_access_key": "synthetic-new",
        }

    @pytest.mark.parametrize(
        "sent",
        [
            {"aws_access_key_id": "synthetic-access-key-0002"},
            {
                "aws_access_key_id": "synthetic-access-key-0002",
                "aws_session_token": "synthetic-session-0002",
            },
        ],
    )
    def test_a_new_access_key_id_without_its_secret_is_refused(
        self, secondary_org_context, secondary_org_client, pushes, sent
    ):
        # A new access key id never pairs with the saved secret.
        org_b, _ = secondary_org_context
        cred = self._bedrock(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._update_bedrock(secondary_org_client, **sent)

        assert response.status_code == 400, response.json()
        assert "aws_secret_access_key is missing" in response.json()["message"]
        assert "synthetic" not in response.content.decode()
        pushes["gateway"].assert_not_called()
        cred.refresh_from_db()
        assert bytes(cred.encrypted_credentials) == saved

    def test_a_new_pair_keeps_the_saved_region_and_drops_the_old_token(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        org_b, _ = secondary_org_context
        cred = self._bedrock(org_b)
        pair = {k: v for k, v in self.AWS_NEW.items() if k != "aws_region"}

        response = self._update_bedrock(secondary_org_client, **pair)

        assert response.status_code == 200, response.json()
        assert self._stored(cred) == {**pair, "aws_region": "eu-west-1"}

    @pytest.mark.parametrize(
        "sent",
        [
            {"aws_region": "eu-west-1"},
            {"aws_secret_access_key": "synthetic-aws-secret-0003"},
            {"aws_session_token": "synthetic-session-0002"},
        ],
    )
    def test_a_new_bedrock_provider_needs_the_aws_pair(
        self, secondary_org_context, secondary_org_client, pushes, sent
    ):
        # A region, or one AWS key, is nothing the gateway can sign with.
        org_b, _ = secondary_org_context

        response = self._update_bedrock(secondary_org_client, **sent)

        assert response.status_code == 400, response.json()
        assert "credentials are required" in response.json()["message"]
        pushes["gateway"].assert_not_called()
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=org_b
        ).exists()

    @pytest.mark.parametrize("route", ["patch", "rotate"])
    @pytest.mark.parametrize(
        ("sent", "missing"),
        [
            ({"aws_secret_access_key": "synthetic-x"}, "aws_access_key_id"),
            (
                {"aws_session_token": "synthetic-x"},
                "aws_access_key_id, aws_secret_access_key",
            ),
            ({"aws_access_key_id": "synthetic-x"}, "aws_secret_access_key"),
        ],
    )
    def test_patch_and_rotate_need_the_aws_pair(
        self, secondary_org_context, secondary_org_client, pushes, route, sent, missing
    ):
        # These replace the saved credentials whole, so one AWS key alone
        # would leave the provider with nothing to sign with.
        org_b, _ = secondary_org_context
        cred = self._bedrock(org_b)
        body = {**sent, "aws_region": "eu-west-1"}

        if route == "patch":
            response = self._patch(secondary_org_client, cred, {"credentials": body})
        else:
            response = self._rotate(secondary_org_client, cred, body)

        assert response.status_code == 400, response.json()
        assert f"Missing: {missing}." in str(response.json())
        assert "synthetic-x" not in response.content.decode()
        pushes["direct"].assert_not_called()
        assert self._stored(cred) == self.AWS_SAVED

    # -- update-provider allows the credential names the others allow ------

    @pytest.mark.parametrize(
        "name", sorted(set(SECRET_CREDENTIAL_FIELDS) - STORED_CREDENTIAL_FIELDS)
    )
    def test_update_provider_refuses_a_name_the_push_would_not_send(
        self, secondary_org_context, secondary_org_client, pushes, name
    ):
        # Saved, the push would leave it out, so the provider would stay
        # without it while the save reported success.
        org_b, _ = secondary_org_context
        cred = self._credential(org_b)
        saved = bytes(cred.encrypted_credentials)

        response = self._update(secondary_org_client, **{name: "synthetic-x"})

        assert response.status_code == 400, response.json()
        assert "can only hold the provider's keys" in response.json()["message"]
        assert "synthetic-x" not in response.content.decode()
        pushes["gateway"].assert_not_called()
        cred.refresh_from_db()
        assert bytes(cred.encrypted_credentials) == saved
        assert "synthetic-x" not in json.dumps(cred.extra_config)

    # -- a NUL character ----------------------------------------------------

    LEGACY_SECRET = "cs-synthetic-legacy-0018-abcdefghijklmnopqrstuvwxyz"

    @pytest.mark.parametrize(
        "extra_config",
        [
            {"z": "\x00"},
            {"vendor": {"client_secret": "__encrypted__", "z": "\x00"}},
            {"z\x00": "a"},
        ],
    )
    def test_patch_refuses_a_nul_character_in_extra_config(
        self, secondary_org_context, secondary_org_client, pushes, extra_config
    ):
        # The database refuses it, and its error quotes the JSON stored
        # around it: here a secret an older save left in extra_config.
        org_b, _ = secondary_org_context
        saved_extra = {
            "client_secret": self.LEGACY_SECRET,
            "vendor": {"client_secret": self.LEGACY_SECRET},
        }
        cred = self._credential(org_b, extra_config=saved_extra)

        response = self._patch(
            secondary_org_client, cred, {"extra_config": extra_config}
        )

        assert response.status_code == 400, response.json()
        assert "NUL character" in str(response.json())
        assert self.LEGACY_SECRET not in response.content.decode()
        pushes["direct"].assert_not_called()
        cred.refresh_from_db()
        assert strip_key_hint(cred.extra_config) == saved_extra

    @pytest.mark.parametrize("route", ["create", "update", "rotate"])
    def test_every_route_refuses_a_nul_character(
        self, secondary_org_context, secondary_org_client, pushes, route
    ):
        org_b, _ = secondary_org_context
        cred = self._credential(org_b) if route == "rotate" else None

        if route == "create":
            response = self._create(
                secondary_org_client,
                {"api_key": self.NEW_KEY},
                extra_config={"z": "\x00"},
            )
        elif route == "update":
            response = self._update(secondary_org_client, team="a\x00b")
        else:
            response = self._rotate(
                secondary_org_client, cred, {"api_key": "sk-synthetic\x00-0019"}
            )

        assert response.status_code == 400, response.json()
        assert "NUL character" in str(response.json())
        if cred is None:
            assert not AgentccProviderCredential.no_workspace_objects.filter(
                organization=org_b
            ).exists()
        else:
            assert self._stored(cred) == {"api_key": self.SAVED_KEY}

    def test_a_database_error_on_patch_logs_and_answers_no_stored_text(
        self, secondary_org_context, secondary_org_client, pushes
    ):
        # Whatever else the database refuses, its error's text, which quotes
        # the stored JSON, reaches neither the log nor the response.
        org_b, _ = secondary_org_context
        cred = self._credential(
            org_b, extra_config={"client_secret": self.LEGACY_SECRET}
        )
        error = DataError(f"JSON data, line 1: ...{self.LEGACY_SECRET}")

        with (
            patch.object(AgentccProviderCredential, "save", side_effect=error),
            patch("agentcc.views.provider_credential.logger") as view_logger,
        ):
            response = self._patch(
                secondary_org_client, cred, {"display_name": "Renamed"}
            )

        assert response.status_code == 400, response.json()
        assert response.json()["message"] == (
            "The provider credential could not be saved (DataError)."
        )
        assert self.LEGACY_SECRET not in response.content.decode()
        assert self.LEGACY_SECRET not in str(view_logger.mock_calls)
        pushes["direct"].assert_not_called()


def test_fetch_models_saved_models_only_allows_read_permissions_and_skips_decrypt():
    """saved_models_only=True only requires IsAuthenticated and never decrypts keys."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from rest_framework.permissions import IsAuthenticated

    from agentcc.views.provider_credential import AgentccProviderCredentialViewSet

    view = AgentccProviderCredentialViewSet()
    view.action = "fetch_models"
    view.request = SimpleNamespace(
        method="POST",
        data={"provider_name": "openai", "saved_models_only": True},
        organization=SimpleNamespace(id="org-1"),
    )

    perms = view.get_permissions()
    assert [type(p) for p in perms] == [IsAuthenticated]

    saved_cred = SimpleNamespace(
        models_list=["gpt-4o", "gpt-4o-mini"],
        encrypted_credentials=b"corrupt-ciphertext",
    )
    qs = MagicMock()
    qs.filter.return_value.first.return_value = saved_cred
    with (
        patch.object(view, "get_queryset", return_value=qs),
        patch(
            "agentcc.views.provider_credential.CredentialManager.decrypt",
            side_effect=AssertionError("decrypt must not run for saved_models_only"),
        ),
    ):
        response = view.fetch_models(view.request)

    assert response.status_code == 200
    assert response.data["result"]["models"] == ["gpt-4o", "gpt-4o-mini"]


def test_fetch_models_live_discovery_keeps_write_permission_and_support_refusal():
    """Live model discovery still requires Member+ write permission and refuses support."""
    from types import SimpleNamespace

    from rest_framework.permissions import IsAuthenticated

    from accounts.permissions import RefusesSupportSession
    from agentcc.permissions import IsOrganizationMemberOrAbove
    from agentcc.views.provider_credential import AgentccProviderCredentialViewSet

    view = AgentccProviderCredentialViewSet()
    view.action = "fetch_models"
    view.request = SimpleNamespace(
        method="POST",
        data={"provider_name": "openai"},
        organization=SimpleNamespace(id="org-1"),
    )

    perm_types = [type(p) for p in view.get_permissions()]
    assert IsAuthenticated in perm_types
    assert IsOrganizationMemberOrAbove in perm_types
    assert RefusesSupportSession in perm_types


def test_fetch_models_inline_api_key_without_provider_name_skips_saved_lookup():
    """Inline api_key live discovery runs cleanly with cred=None (no UnboundLocalError)."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from agentcc.views.provider_credential import AgentccProviderCredentialViewSet

    view = AgentccProviderCredentialViewSet()
    view.action = "fetch_models"
    view.request = SimpleNamespace(
        method="POST",
        data={
            "api_key": "sk-inline-test",
            "base_url": "https://api.openai.com/v1",
            "api_format": "openai",
        },
        organization=SimpleNamespace(id="org-1"),
    )

    with (
        patch.object(
            view,
            "get_queryset",
            side_effect=AssertionError(
                "inline api_key without provider_name must not query saved creds"
            ),
        ),
        patch(
            "agentcc.views.provider_credential.CredentialManager.decrypt",
            side_effect=AssertionError(
                "decrypt must not run without a saved credential"
            ),
        ),
        patch.object(
            view,
            "_fetch_models_from_provider",
            return_value=["gpt-4o"],
        ) as mock_fetch,
    ):
        response = view.fetch_models(view.request)

    assert response.status_code == 200
    assert response.data["result"]["models"] == ["gpt-4o"]
    mock_fetch.assert_called_once()


def test_fetch_models_string_false_saved_models_only_is_not_treated_as_true():
    """Only boolean True opts into saved_models_only read mode in both permission and action."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from accounts.permissions import RefusesSupportSession
    from agentcc.permissions import IsOrganizationMemberOrAbove
    from agentcc.views.provider_credential import AgentccProviderCredentialViewSet

    view = AgentccProviderCredentialViewSet()
    view.action = "fetch_models"
    view.request = SimpleNamespace(
        method="POST",
        data={
            "api_key": "sk-inline-test",
            "base_url": "https://api.openai.com/v1",
            "api_format": "openai",
            "saved_models_only": "false",
        },
        organization=SimpleNamespace(id="org-1"),
    )

    perm_types = [type(p) for p in view.get_permissions()]
    assert IsOrganizationMemberOrAbove in perm_types
    assert RefusesSupportSession in perm_types

    with patch.object(
        view,
        "_fetch_models_from_provider",
        return_value=["gpt-4o-mini"],
    ) as mock_fetch:
        response = view.fetch_models(view.request)

    assert response.status_code == 200
    assert response.data["result"]["models"] == ["gpt-4o-mini"]
    mock_fetch.assert_called_once()
