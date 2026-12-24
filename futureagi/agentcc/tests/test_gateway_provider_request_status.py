"""A provider's status follows the organization's own requests of the last 24 hours."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from agentcc.models import AgentccRequestLog, AgentccRequestMetricBucket
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.services.gateway_client import GatewayClientError
from integrations.services.credentials import CredentialManager

PROVIDER = "openai"
PROVIDERS = "/agentcc/gateways/default/providers/"

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture(autouse=True)
def provider_credential(user):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=user.organization,
        provider_name=PROVIDER,
        display_name="OpenAI",
        encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-test"}),
        api_format="openai",
        models_list=["gpt-4o"],
    )


@pytest.fixture
def gateway():
    with patch("agentcc.views.gateway.get_gateway_client") as get_client:
        client = get_client.return_value
        client.provider_health.return_value = {
            "providers": [
                {"id": PROVIDER, "healthy": True, "circuit_state": "closed"},
            ]
        }
        client.get_org_models.return_value = {"data": []}
        yield client


def _requests(organization, count, status_code=200, **fields):
    for _ in range(count):
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id=f"req-{uuid.uuid4().hex[:12]}",
            model="gpt-4o",
            provider=PROVIDER,
            latency_ms=100,
            status_code=status_code,
            is_error=status_code >= 400,
            started_at=timezone.now() - timedelta(minutes=5),
            **fields,
        )


def _provider(auth_client):
    response = auth_client.get(PROVIDERS)
    assert response.status_code == 200, response.json()
    [provider] = response.json()["result"]["providers"]
    return provider


@pytest.mark.parametrize(
    ("answered", "failed", "status"),
    [
        (0, 4, "healthy"),
        (5, 0, "healthy"),
        (10, 1, "healthy"),
        (9, 1, "degraded"),
        (6, 5, "degraded"),
        (5, 5, "unhealthy"),
        (0, 5, "unhealthy"),
    ],
    ids=[
        "too_few_to_tell",
        "none_failed",
        "under_10_percent",
        "10_percent",
        "45_percent",
        "50_percent",
        "all_failed",
    ],
)
def test_status_follows_the_share_of_failed_requests(
    gateway, auth_client, organization, answered, failed, status
):
    _requests(organization, answered)
    _requests(organization, failed, status_code=502)

    provider = _provider(auth_client)

    assert provider["request_count"] == answered + failed
    assert provider["status"] == status
    assert provider["healthy"] is (status != "unhealthy")


def test_status_does_not_need_the_gateways_health_answer(
    gateway, auth_client, organization
):
    gateway.provider_health.side_effect = GatewayClientError("down")
    _requests(organization, 6, status_code=502)

    with patch("agentcc.views.gateway.logger") as logger:
        provider = _provider(auth_client)

    assert provider["status"] == "unhealthy"
    assert provider["healthy"] is False
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args == ("providers_health_read_failed",)


@pytest.mark.parametrize("block_code", [403, 446])
def test_guardrail_blocks_are_not_failures_of_the_provider(
    gateway, auth_client, organization, block_code
):
    _requests(organization, 5)
    _requests(organization, 5, status_code=block_code, guardrail_triggered=True)

    provider = _provider(auth_client)

    assert provider["request_count"] == 5
    assert provider["error_rate"] == 0
    assert provider["status"] == "healthy"


@pytest.mark.parametrize(
    ("status_code", "fields"),
    [
        (429, {"error_category": "rate_limit", "error_source": "gateway"}),
        (429, {"error_category": "budget", "error_source": "gateway"}),
        (499, {"error_source": "client"}),
        (400, {"error_category": "", "error_source": "gateway"}),
        (403, {"error_category": None, "error_source": "gateway"}),
        (503, {"error_code": "budget_state_unavailable", "error_source": "gateway"}),
        (503, {"error_code": "guardrail_unavailable", "error_source": "gateway"}),
        (503, {"error_code": "provider_busy", "error_source": "gateway"}),
    ],
    ids=[
        "rate_limit",
        "budget",
        "ended_by_the_caller",
        "bad_request",
        "not_allowed",
        "budget_not_known",
        "guardrail_not_run",
        "no_free_place",
    ],
)
def test_requests_the_provider_did_not_fail_are_not_counted(
    gateway, auth_client, organization, status_code, fields
):
    _requests(organization, 5, error_source="", error_category="")
    _requests(organization, 5, status_code=status_code, **fields)

    provider = _provider(auth_client)

    assert provider["request_count"] == 5
    assert provider["error_rate"] == 0
    assert provider["status"] == "healthy"


def test_a_rate_limit_of_the_provider_itself_counts(gateway, auth_client, organization):
    _requests(
        organization,
        5,
        status_code=429,
        error_category="provider",
        error_source="provider",
    )

    assert _provider(auth_client)["status"] == "unhealthy"


@pytest.mark.parametrize(
    ("status_code", "source", "category"),
    [(502, None, None), (403, "provider", "provider"), (404, "gateway", "provider")],
)
def test_a_failure_after_a_guardrail_warning_still_counts(
    gateway, auth_client, organization, status_code, source, category
):
    _requests(
        organization,
        5,
        status_code=status_code,
        guardrail_triggered=True,
        error_source=source,
        error_category=category,
    )

    provider = _provider(auth_client)

    assert provider["error_rate"] == 100
    assert provider["status"] == "unhealthy"


def test_requests_on_credits_say_nothing_about_the_organizations_provider(
    gateway, auth_client, organization
):
    _requests(organization, 5, billing_mode="byok")
    _requests(organization, 5, status_code=502, billing_mode="managed")

    provider = _provider(auth_client)

    assert provider["request_count"] == 5
    assert provider["error_rate"] == 0
    assert provider["status"] == "healthy"


def test_totals_without_logs_are_shown_and_give_no_status(
    gateway, auth_client, organization
):
    # Log storage off. The five failures may be the organization's own limits or
    # guardrail blocks: the totals do not say, so they blame no provider.
    AgentccRequestMetricBucket.no_workspace_objects.create(
        organization=organization,
        bucket_start=timezone.now() - timedelta(minutes=5),
        model="gpt-4o",
        provider=PROVIDER,
        request_count=10,
        error_count=5,
        latency_ms_sum=1000,
    )

    provider = _provider(auth_client)

    assert provider["request_count"] == 10
    assert provider["error_rate"] == 50
    assert provider["status"] == "healthy"
    assert provider["healthy"] is True

    # The gateway's own health check still counts, and so do stored requests.
    _requests(organization, 5, status_code=500)
    assert _provider(auth_client)["status"] == "unhealthy"
