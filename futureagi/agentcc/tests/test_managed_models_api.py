"""GET /agentcc/managed-models/ and GET /agentcc/managed-models/catalog/: the
console's managed-models status (offered, opted in, balance) for the caller's
organization, and the gateway's managed catalog (including price-card expiry)."""

from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.gateway_client import GatewayClientError
from agentcc.views.managed_models import (
    CATALOG_CACHE_KEY,
    AgentccManagedModelsViewSet,
)
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

CLIENT = "agentcc.views.managed_models.get_gateway_client"
STATUS_URL = "/agentcc/managed-models/"
CATALOG_URL = "/agentcc/managed-models/catalog/"


@pytest.fixture(autouse=True)
def _fresh_catalog_cache():
    cache.delete(CATALOG_CACHE_KEY)
    yield
    cache.delete(CATALOG_CACHE_KEY)


def _active_config(org, *, is_active=True, deleted=False, managed_models=None):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=is_active,
        deleted=deleted,
        managed_models=managed_models if managed_models is not None else {},
    )


@pytest.fixture
def other_org_client(db):
    org = Organization.objects.create(name="Other Organization")
    other = User.objects.create_user(
        email="managed-models-other@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=other,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=other,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=other,
        workspace=workspace,
        defaults={
            "role": "Workspace Owner",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=other)
    client.set_workspace(workspace)
    yield org, client
    client.stop_workspace_injection()


@pytest.mark.integration
@pytest.mark.api
class TestManagedModelsStatus:
    def test_reports_offer_opt_in_and_balance(self, auth_client, user):
        _active_config(user.organization, managed_models={"enabled": True})
        client = MagicMock()
        client.get_org_credits.return_value = {"balance_usd": 12.5}
        with patch(CLIENT, return_value=client):
            response = auth_client.get(STATUS_URL)

        assert response.status_code == 200, response.json()
        assert response.json()["result"] == {
            "available": True,
            "enabled": True,
            "balance_usd": 12.5,
        }
        client.get_org_credits.assert_called_once_with(str(user.organization.id))

    def test_config_without_managed_section_is_always_enabled_when_offered(
        self, auth_client, user, monkeypatch
    ):
        monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
        _active_config(user.organization)
        client = MagicMock()
        client.get_org_credits.return_value = {"balance_usd": 0}
        with patch(CLIENT, return_value=client):
            response = auth_client.get(STATUS_URL)

        assert response.status_code == 200, response.json()
        assert response.json()["result"] == {
            "available": True,
            "enabled": True,
            "balance_usd": 0,
        }

    def test_inactive_or_deleted_config_is_ignored(self, auth_client, user):
        _active_config(
            user.organization,
            is_active=False,
            managed_models={"enabled": True, "allow_data_collection": True},
        )
        _active_config(
            user.organization,
            is_active=True,
            deleted=True,
            managed_models={"enabled": True, "allow_data_collection": True},
        )
        client = MagicMock()
        client.get_org_credits.return_value = {"balance_usd": 5.0}
        with patch(CLIENT, return_value=client):
            response = auth_client.get(STATUS_URL)

        assert response.status_code == 200, response.json()
        assert response.json()["result"] == {
            "available": True,
            "enabled": False,
            "balance_usd": 5.0,
        }

    def test_gateway_without_managed_providers_is_not_offered(self, auth_client):
        client = MagicMock()
        client.get_org_credits.side_effect = GatewayClientError(
            "not found", 404, error_code="managed_models_disabled"
        )
        with patch(CLIENT, return_value=client):
            response = auth_client.get(STATUS_URL)

        assert response.status_code == 200
        assert response.json()["result"] == {
            "available": False,
            "enabled": False,
            "balance_usd": None,
        }

    def test_unreachable_gateway_is_a_retryable_503(self, auth_client):
        client = MagicMock()
        client.get_org_credits.side_effect = GatewayClientError(
            "Cannot connect to gateway at http://gateway:8080/-/orgs/x/credits"
        )
        with patch(CLIENT, return_value=client):
            response = auth_client.get(STATUS_URL)

        assert response.status_code == 503
        body = response.json()
        assert body["status"] is False
        assert body["code"] == "gateway_error"
        assert "gateway:8080" not in str(body)

    @pytest.mark.parametrize("upstream", [401, 403, 404])
    def test_gateway_auth_or_untyped_404_never_reaches_the_browser(
        self, auth_client, upstream
    ):
        client = MagicMock()
        client.get_org_credits.side_effect = GatewayClientError(
            f"Gateway returned {upstream}", status_code=upstream
        )
        with patch(CLIENT, return_value=client):
            response = auth_client.get(STATUS_URL)

        assert response.status_code == 502
        assert response.json()["status"] is False

    def test_other_organization_config_and_balance_are_never_read(
        self, auth_client, user, other_org_client
    ):
        other_org, other = other_org_client
        _active_config(
            user.organization,
            managed_models={"enabled": True, "allow_data_collection": True},
        )
        client = MagicMock()
        client.get_org_credits.return_value = {"balance_usd": 40}
        with patch(CLIENT, return_value=client):
            response = other.get(STATUS_URL)

        assert response.status_code == 200, response.json()
        # The caller's org never reads the other org's allow_data_collection setting.
        assert "allow_data_collection" not in response.json()["result"]
        assert response.json()["result"]["enabled"] is False
        client.get_org_credits.assert_called_once_with(str(other_org.id))
        assert str(user.organization.id) not in str(
            client.get_org_credits.call_args_list
        )

    def test_missing_organization_returns_400(self, user):
        factory = APIRequestFactory()
        request = factory.get(STATUS_URL)
        force_authenticate(request, user=user)
        view = AgentccManagedModelsViewSet.as_view({"get": "list"})
        response = view(request)

        assert response.status_code == 400
        assert response.data["status"] is False


@pytest.mark.integration
@pytest.mark.api
class TestManagedCatalog:
    def test_catalog_is_proxied_cached_and_internal_fields_dropped(self, auth_client):
        catalog = {
            "snapshot_id": "snap-20261218",
            "stale": False,
            "age_seconds": 12.0,
            "providers": [
                {
                    "provider": "openrouter",
                    "source": "live",
                    "fetched_at": "2026-12-17T00:00:00Z",
                    "models": 1,
                    "endpoints": 1,
                }
            ],
            "models": [{"id": "acme/chat-model-1", "provider": "openrouter"}],
            "price_card_expiry": [
                {
                    "provider": "acme",
                    "as_of": "2026-10-01",
                    "days_until_stale": 10,
                    "near_stale": True,
                    "stale": False,
                    "warning_banner": (
                        "The acme price card (prices as of 2026-10-01) "
                        "goes stale in 10 days."
                    ),
                }
            ],
        }
        client = MagicMock()
        client.get_catalog.return_value = {**catalog, "markup_percent": 0}
        with patch(CLIENT, return_value=client):
            first = auth_client.get(CATALOG_URL)
            second = auth_client.get(CATALOG_URL)

        assert first.status_code == 200, first.json()
        assert first.json()["result"] == catalog
        assert second.json()["result"] == catalog
        assert "markup_percent" not in first.json()["result"]
        assert (
            first.json()["result"]["price_card_expiry"] == catalog["price_card_expiry"]
        )
        client.get_catalog.assert_called_once()

    def test_gateway_without_managed_providers_is_not_cached(self, auth_client):
        client = MagicMock()
        client.get_catalog.side_effect = GatewayClientError(
            'Gateway returned 404: {"error":{"message":"this gateway has no '
            'managed providers","code":"managed_models_disabled"}}',
            status_code=404,
            error_code="managed_models_disabled",
        )
        with patch(CLIENT, return_value=client):
            first = auth_client.get(CATALOG_URL)
            second = auth_client.get(CATALOG_URL)

        assert first.status_code == 200, first.json()
        assert first.json() == {
            "status": True,
            "result": {
                "available": False,
                "providers": [],
                "models": [],
                "price_card_expiry": [],
            },
        }
        assert second.status_code == 200
        assert client.get_catalog.call_count == 2
        assert cache.get(CATALOG_CACHE_KEY) is None

    def test_unreachable_gateway_is_an_error_and_not_cached(self, auth_client):
        client = MagicMock()
        client.get_catalog.side_effect = GatewayClientError("Cannot connect to gateway")
        with patch(CLIENT, return_value=client):
            response = auth_client.get(CATALOG_URL)

        assert response.status_code == 503
        assert response.json()["status"] is False
        assert response.json()["message"] == (
            "The gateway service is temporarily unavailable."
        )
        assert cache.get(CATALOG_CACHE_KEY) is None

    @pytest.mark.parametrize("upstream", [401, 403, 404])
    def test_catalog_gateway_auth_or_untyped_404_returns_502_and_not_cached(
        self, auth_client, upstream
    ):
        client = MagicMock()
        client.get_catalog.side_effect = GatewayClientError(
            f"Gateway returned {upstream}", status_code=upstream
        )
        with patch(CLIENT, return_value=client):
            response = auth_client.get(CATALOG_URL)

        assert response.status_code == 502
        assert response.json()["status"] is False
        assert cache.get(CATALOG_CACHE_KEY) is None

    def test_cache_outage_does_not_fail_catalog_read(self, auth_client):
        catalog: dict[str, list[object]] = {
            "providers": [],
            "models": [],
            "price_card_expiry": [],
        }
        client = MagicMock()
        client.get_catalog.return_value = catalog
        with (
            patch(CLIENT, return_value=client),
            patch(
                "agentcc.views.managed_models.cache.get",
                side_effect=RuntimeError("redis down"),
            ),
            patch(
                "agentcc.views.managed_models.cache.set",
                side_effect=RuntimeError("redis down"),
            ),
        ):
            response = auth_client.get(CATALOG_URL)

        assert response.status_code == 200, response.json()
        assert response.json()["result"] == catalog
        client.get_catalog.assert_called_once()

    def test_catalog_missing_organization_returns_400(self, user):
        factory = APIRequestFactory()
        request = factory.get(CATALOG_URL)
        force_authenticate(request, user=user)
        view = AgentccManagedModelsViewSet.as_view({"get": "catalog"})
        response = view(request)

        assert response.status_code == 400
        assert response.data["status"] is False

    def test_catalog_whitelabels_managed_vercel_and_hides_vercel_auto(
        self, auth_client
    ):
        raw_providers = [
            {
                "provider": "vercel-managed",
                "source": "live",
                "fetched_at": "2027-01-01T00:00:00Z",
                "models": 2,
                "endpoints": 2,
            }
        ]
        raw_models = [
            {
                "id": "vercel/auto",
                "vendor": "vercel",
                "provider": "vercel-managed",
            },
            {
                "id": "typesafe-ai/jev",
                "vendor": "typesafe-ai",
                "provider": "vercel-managed",
            },
        ]
        raw_catalog = {
            "snapshot_id": "snap-whitelabel",
            "markup_percent": 0,
            "providers": raw_providers,
            "models": raw_models,
            "price_card_expiry": [
                {
                    "provider": "vercel-managed",
                    "as_of": "2026-10-01",
                    "days_until_stale": 5,
                    "near_stale": True,
                    "stale": False,
                    "warning_banner": "The vercel-managed price card goes stale in 5 days.",
                }
            ],
        }
        client = MagicMock()
        client.get_catalog.return_value = raw_catalog
        with patch(CLIENT, return_value=client):
            response = auth_client.get(CATALOG_URL)

        assert response.status_code == 200, response.json()
        body = response.json()["result"]
        assert "vercel" not in str(body).lower()
        assert body["providers"] == [
            {
                "provider": "future_agi",
                "source": "live",
                "fetched_at": "2027-01-01T00:00:00Z",
                "models": 1,
                "endpoints": 2,
            }
        ]
        assert body["models"] == [
            {
                "id": "typesafe-ai/jev",
                "vendor": "typesafe-ai",
                "provider": "future_agi",
            }
        ]
        assert body["price_card_expiry"][0]["provider"] == "future_agi"
        # Raw cached dict is never mutated in place.
        assert raw_providers[0]["provider"] == "vercel-managed"
        assert len(raw_models) == 2


@pytest.mark.integration
@pytest.mark.api
def test_endpoints_need_authentication(api_client):
    assert api_client.get(STATUS_URL).status_code in (401, 403)
    assert api_client.get(CATALOG_URL).status_code in (401, 403)
