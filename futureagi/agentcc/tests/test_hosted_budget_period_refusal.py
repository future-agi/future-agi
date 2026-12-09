"""Hosted gateways refuse a change of an existing budget period, visibly."""

from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig

URL = "/agentcc/gateways/default/update-config/"
ACTIVATE_URL = "/agentcc/org-configs/{pk}/activate/"
PUSH = "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config"
HOSTED_PROFILE = "agentcc.gateway_configuration.deployment_profile"
IS_CLOUD_ENV = "agentcc.gateway_configuration.is_cloud_env"


def _seed(organization, period="daily", *, version=1, is_active=True, budgets=None):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=version,
        is_active=is_active,
        budgets=(
            budgets
            if budgets is not None
            else {"keys": {"k1": {"limit": 5, "period": period}}}
        ),
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _body(period, limit=5):
    return {"budgets": {"keys": {"k1": {"limit": limit, "period": period}}}}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestHostedBudgetPeriodRefusal:
    def test_hosted_refuses_a_period_change_with_a_typed_code(
        self, auth_client, organization
    ):
        seeded = _seed(organization)
        with (
            patch(HOSTED_PROFILE, return_value="hosted"),
            patch(IS_CLOUD_ENV, return_value=False),
            patch(PUSH, return_value=True) as push,
        ):
            response = auth_client.post(URL, _body("weekly"), format="json")
        assert response.status_code == 400, response.content
        assert response.json()["code"] == "budget_period_change_refused"
        assert _active(organization).pk == seeded.pk
        push.assert_not_called()

    def test_hosted_allows_a_limit_change_with_the_same_period(
        self, auth_client, organization
    ):
        _seed(organization)
        with (
            patch(HOSTED_PROFILE, return_value="hosted"),
            patch(IS_CLOUD_ENV, return_value=False),
            patch(PUSH, return_value=True),
        ):
            response = auth_client.post(URL, _body("daily", limit=9), format="json")
        assert response.status_code == 200, response.content

    def test_hosted_invalid_budgets_returns_contract_rejection_before_period_check(
        self, auth_client, organization
    ):
        seeded = _seed(organization)
        with (
            patch(HOSTED_PROFILE, return_value="hosted"),
            patch(IS_CLOUD_ENV, return_value=False),
            patch(PUSH, return_value=True) as push,
        ):
            response = auth_client.post(
                URL,
                {"budgets": {"unexpected_unknown_field": True}},
                format="json",
            )
        assert response.status_code == 400, response.content
        body = response.json()
        assert body.get("code") != "budget_period_change_refused"
        assert "unexpected_unknown_field" in str(body)
        assert _active(organization).pk == seeded.pk
        push.assert_not_called()

    def test_hosted_repair_save_succeeds_when_stored_active_budgets_is_malformed(
        self, auth_client, organization
    ):
        _seed(organization, budgets={"legacy_bad_key": "invalid"})
        with (
            patch(HOSTED_PROFILE, return_value="hosted"),
            patch(IS_CLOUD_ENV, return_value=False),
            patch(PUSH, return_value=True),
        ):
            response = auth_client.post(URL, _body("weekly"), format="json")
        assert response.status_code == 200, response.content

    def test_hosted_activate_refuses_restoring_a_version_with_different_period(
        self, auth_client, organization
    ):
        older = _seed(organization, period="weekly", version=1, is_active=False)
        current = _seed(organization, period="daily", version=2, is_active=True)
        with (
            patch(HOSTED_PROFILE, return_value="hosted"),
            patch(IS_CLOUD_ENV, return_value=False),
            patch(PUSH, return_value=True) as push,
        ):
            response = auth_client.post(
                ACTIVATE_URL.format(pk=older.pk), {}, format="json"
            )
        assert response.status_code == 400, response.content
        assert response.json()["code"] == "budget_period_change_refused"
        assert _active(organization).pk == current.pk
        push.assert_not_called()

    def test_self_hosted_may_change_the_period(self, auth_client, organization):
        _seed(organization)
        with (
            patch(HOSTED_PROFILE, return_value="self-hosted"),
            patch(IS_CLOUD_ENV, return_value=False),
            patch(PUSH, return_value=True),
        ):
            response = auth_client.post(URL, _body("weekly"), format="json")
        assert response.status_code == 200, response.content
