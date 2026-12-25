"""A provider's status follows the organization's own requests of the last 24 hours."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from agentcc.models import (
    AgentccRequestAttempt,
    AgentccRequestLog,
    AgentccRequestMetricBucket,
)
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


def _requests(organization, count, status_code=200, minutes_ago=5, **fields):
    for _ in range(count):
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id=f"req-{uuid.uuid4().hex[:12]}",
            model="gpt-4o",
            provider=PROVIDER,
            latency_ms=100,
            status_code=status_code,
            is_error=status_code >= 400,
            started_at=timezone.now() - timedelta(minutes=minutes_ago),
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


FAILED = {"provider": PROVIDER, "outcome": "error", "latency_ms": 20}
OTHER = "anthropic"


def _saved_by_fallback(
    organization, *tries, answered_by=OTHER, minutes_ago=5, **fields
):
    """A request with the attempts ``tries`` that ``answered_by`` then answered."""
    request_id = f"req-{uuid.uuid4().hex[:12]}"
    log = AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        request_id=request_id,
        provider=answered_by,
        latency_ms=900,
        status_code=200,
        attempt_count=len(tries) + 1,
        started_at=timezone.now() - timedelta(minutes=minutes_ago),
        **fields,
    )
    answer = {"provider": answered_by, "outcome": "success", "latency_ms": 880}
    for index, attempt in enumerate((*tries, answer), 1):
        AgentccRequestAttempt.objects.create(
            organization=organization,
            request_log=log,
            request_id=request_id,
            attempt_id=f"{request_id}.{index}",
            index=index,
            kind="primary" if index == 1 else "model_fallback",
            **attempt,
        )


@pytest.mark.parametrize("outcome", ["error", "timeout", "circuit_open", "hollow"])
def test_a_failure_that_a_fallback_saved_counts_for_the_provider_that_failed(
    gateway, auth_client, organization, outcome
):
    for _ in range(5):
        _saved_by_fallback(organization, {**FAILED, "outcome": outcome})

    provider = _provider(auth_client)

    assert provider["request_count"] == 5
    assert provider["error_rate"] == 100
    assert provider["avg_latency"] == 20
    assert provider["status"] == "unhealthy"


def test_a_request_counts_once_for_a_provider_it_was_tried_at_twice(
    gateway, auth_client, organization
):
    _saved_by_fallback(organization, FAILED, FAILED)

    assert _provider(auth_client)["request_count"] == 1


def test_a_request_the_provider_answered_in_the_end_is_no_failure(
    gateway, auth_client, organization
):
    _saved_by_fallback(organization, FAILED, answered_by=PROVIDER)

    provider = _provider(auth_client)

    assert provider["request_count"] == 1
    assert provider["error_rate"] == 0


def test_a_failure_saved_by_the_same_provider_on_credits_counts(
    gateway, auth_client, organization
):
    # The organization's own key failed, and the provider of that name on Future
    # AGI credits answered.
    for _ in range(5):
        _saved_by_fallback(
            organization,
            {**FAILED, "credential_type": "byok"},
            answered_by=PROVIDER,
            billing_mode="managed",
        )

    provider = _provider(auth_client)

    assert provider["request_count"] == 5
    assert provider["error_rate"] == 100
    assert provider["status"] == "unhealthy"


def test_a_provider_that_no_request_reached_has_no_latency(
    gateway, auth_client, organization
):
    _saved_by_fallback(organization, {**FAILED, "latency_ms": None})

    provider = _provider(auth_client)

    assert provider["request_count"] == 1
    assert provider["avg_latency"] is None


@pytest.mark.parametrize(
    ("attempt", "billing_mode", "counted"),
    [
        ({"credential_type": "byok"}, "managed", 1),
        ({"credential_type": "managed"}, "byok", 0),
        ({"outcome": "skipped"}, "byok", 0),
        ({"outcome": "discarded"}, "byok", 0),
        ({"error_origin": "gateway", "error_class": "upstream_5xx"}, "byok", 0),
        ({"error_origin": "upstream", "error_class": "upstream_5xx"}, "byok", 1),
        ({"error_origin": "gateway", "error_class": "unknown"}, "byok", 1),
    ],
    ids=[
        "own_key_failed_credits_answered",
        "credits_failed",
        "skipped",
        "discarded",
        "no_free_place",
        "answered_5xx",
        "answer_not_readable",
    ],
)
def test_which_tries_count_as_failures_of_the_organizations_provider(
    gateway, auth_client, organization, attempt, billing_mode, counted
):
    _saved_by_fallback(organization, {**FAILED, **attempt}, billing_mode=billing_mode)

    assert _provider(auth_client)["request_count"] == counted


def test_saved_failures_of_another_organization_are_not_counted(
    gateway, auth_client, organization
):
    _saved_by_fallback(Organization.objects.create(name="Other org"), FAILED)

    assert _provider(auth_client)["request_count"] == 0


def test_recent_calls_are_those_of_the_last_five_minutes(
    gateway, auth_client, organization
):
    _requests(organization, 4, status_code=502)
    _saved_by_fallback(organization, FAILED, minutes_ago=30)

    provider = _provider(auth_client)
    assert (provider["recent_calls"], provider["recent_failures"]) == (0, 0)

    _requests(organization, 2, minutes_ago=1)
    _requests(organization, 1, status_code=502, minutes_ago=1)
    _saved_by_fallback(organization, FAILED, minutes_ago=1)
    AgentccRequestMetricBucket.no_workspace_objects.create(
        organization=organization,
        bucket_start=timezone.now().replace(second=0, microsecond=0),
        provider=PROVIDER,
        request_count=3,
        error_count=1,
    )

    provider = _provider(auth_client)
    assert (provider["recent_calls"], provider["recent_failures"]) == (7, 3)
    assert provider["request_count"] == 12
