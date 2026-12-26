"""A tag budget holds every request with its tag once somebody saved it, and the
Budgets page reads what the gateway counted for it, and what the organization spent."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from agentcc.models import AgentccOrgConfig, AgentccRequestLog
from agentcc.services.config_push import _transform_budgets
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.request_tag_budgets import mark_saved_tag_budgets

UPDATE = "/agentcc/gateways/default/update-config/"
VERSIONS = "/agentcc/org-configs/"
SPEND = "/agentcc/spend-summary/"
TAG = "season:winter"
OLD = {"limit": 5, "hard": True}
SAVED = {**OLD, "request_tags": True}


def _tags(*entries):
    names = ("season:winter", "season:summer")
    return {"tags": dict(zip(names, entries, strict=False))}


@pytest.mark.parametrize(
    ("sent", "before", "stored"),
    [
        (_tags(OLD), {}, _tags(SAVED)),
        (_tags({**OLD, "limit": 9}), _tags(OLD), _tags({**SAVED, "limit": 9})),
        (_tags(SAVED), _tags(OLD), _tags(SAVED)),
        ({"tags": {TAG: {**OLD, "requestTags": True}}}, _tags(OLD), _tags(SAVED)),
        (_tags(OLD), _tags(SAVED), _tags(SAVED)),
        (_tags(OLD), _tags(OLD), _tags(OLD)),
        (_tags(OLD, OLD), _tags(OLD), _tags(OLD, SAVED)),
        ({"org_limit": 3}, _tags(OLD), {"org_limit": 3}),
        (None, _tags(OLD), None),
    ],
    ids=[
        "new",
        "changed",
        "saved again",
        "saved again, other name",
        "an old page sends a saved one without the mark",
        "sent back as it was",
        "a new one beside it",
        "no tags",
        "no section",
    ],
)
def test_which_tag_budgets_somebody_saved(sent, before, stored):
    assert mark_saved_tag_budgets(sent, before) == stored


@pytest.fixture
def old_budget(organization):
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True),
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ),
    ):
        yield AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True, budgets=_tags(OLD)
        )


def _stored(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    ).budgets["tags"]


def test_only_a_save_of_the_budget_itself_marks_it(
    auth_client, organization, old_budget
):
    def save(url, **sections):
        reply = auth_client.post(url, sections, format="json")
        assert reply.status_code == 200, reply.content

    save(UPDATE, budgets={"org_limit": 50})
    save(UPDATE, tool_policy={"enabled": False})
    save(VERSIONS, budgets={"org_limit": 60, **_tags(OLD)})
    assert _stored(organization) == {TAG: OLD}

    save(UPDATE, budgets={"tags": {TAG: {"request_tags": True}}})
    assert _stored(organization) == {TAG: SAVED}
    # The gateway is told.
    assert _transform_budgets(_tags(SAVED))["tags"][TAG]["request_tags"] is True

    auth_client.post(f"{VERSIONS}{old_budget.pk}/activate/")
    assert _stored(organization) == {TAG: OLD}

    save(UPDATE, budgets={"tags": {TAG: {"limit": 7}}})
    assert _stored(organization) == {TAG: {**SAVED, "limit": 7}}


def _gateway(answer):
    client = MagicMock()
    if isinstance(answer, Exception):
        client.get_tag_budgets.side_effect = answer
    else:
        client.get_tag_budgets.return_value = answer
    return patch(
        "agentcc.services.gateway_client.get_gateway_client", return_value=client
    )


def test_an_admin_reads_what_the_gateway_counted(auth_client, old_budget):
    tags = {
        TAG: {"period": "monthly", "spent_usd": 1.25},
        "season:summer": {"period": "monthly", "spent_usd": None},
        "season:spring": {"period": "daily", "spent_usd": 9},
    }
    with _gateway({"org_id": "x", "tags": tags}):
        result = auth_client.get(SPEND, {"period": "monthly"}).json()["result"]
    assert result["tag_spend"] == {TAG: 1.25}
    assert "organization_spend" not in result

    for away in (GatewayClientError("gone", 502), {"unexpected": True}):
        with _gateway(away):
            reply = auth_client.get(SPEND, {"period": "monthly"})
        assert (reply.status_code, reply.json()["result"]["tag_spend"]) == (200, {})


def test_without_a_tag_budget_the_gateway_is_not_asked(auth_client, organization):
    with _gateway({"tags": {}}) as factory:
        result = auth_client.get(SPEND, {"period": "monthly"}).json()["result"]
    assert "tag_spend" not in result
    factory.assert_not_called()


@pytest.mark.parametrize("default", [True, False], ids=["default", "another"])
def test_a_member_reads_the_organizations_spend_where_analytics_shows_it(
    organization, workspace, default
):
    from accounts.models.workspace import Workspace
    from agentcc.tests.test_spend_summary import _jwt_client, _make_org_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    if not default:
        workspace = Workspace.objects.create(
            name="Another", organization=organization, created_by=workspace.created_by
        )
    member = _make_org_user(
        organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        workspace=workspace,
    )
    now = timezone.now()
    for name, cost in (("a", "7.50"), ("b", "4.25")):
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id=name,
            started_at=now,
            status_code=200,
            cost=Decimal(cost),
        )

    client = _jwt_client(member)
    client.defaults["HTTP_X_WORKSPACE_ID"] = str(workspace.pk)
    result = client.get(SPEND, {"period": "daily"}).json()["result"]
    shown = client.get(
        "/agentcc/analytics/overview/",
        {"start": (now - timedelta(hours=1)).isoformat()},
    ).json()["result"]["total_cost"]

    assert result["orgs"] == {}
    assert "tag_spend" not in result
    shown = shown["value"] if isinstance(shown, dict) else shown
    assert float(shown or 0) == pytest.approx(11.75 if default else 0)
    if default:
        assert result["organization_spend"] == pytest.approx(11.75)
    else:
        assert "organization_spend" not in result
