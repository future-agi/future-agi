"""A tag budget holds every request with its tag once somebody saved it, and the
Budgets page reads what the gateway counted for it, and what the organization spent."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from agentcc.models import (
    AgentccHeldRequestTags,
    AgentccOrgConfig,
    AgentccRequestLog,
)
from agentcc.services.config_push import (
    _build_payload,
    _set_org_config,
    push_org_config,
)
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.org_config_writer import write_config_version
from agentcc.services.request_tag_budgets import (
    OLDER_GATEWAY,
    older_gateway_note,
    remember_older_gateway,
    save_tag_budgets,
    with_request_tags,
)

UPDATE = "/agentcc/gateways/default/update-config/"
VERSIONS = "/agentcc/org-configs/"
READ = "/agentcc/gateways/default/config/"
SPEND = "/agentcc/spend-summary/"
TAG = "season:winter"
OLD = {"limit": 5, "hard": True}
ASKED = {**OLD, "request_tags": True}


def _tags(*entries):
    names = ("season:winter", "season:summer")
    return {"tags": dict(zip(names, entries, strict=False))}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("sent", "before", "held", "holds"),
    [
        (_tags(OLD), {}, [], [TAG]),
        (_tags({**OLD, "limit": 9}), _tags(OLD), [], [TAG]),
        (_tags(ASKED), _tags(OLD), [], [TAG]),
        ({"tags": {TAG: {**OLD, "requestTags": True}}}, _tags(OLD), [], [TAG]),
        (_tags(OLD), _tags(OLD), [TAG], [TAG]),
        (_tags(OLD), _tags(OLD), [], []),
        (_tags(OLD, OLD), _tags(OLD), [], ["season:summer"]),
        ({"org_limit": 3}, _tags(OLD), [TAG], []),
        ({"org_limit": 3}, {"org_limit": 2}, [], []),
        (None, _tags(OLD), [], []),
    ],
    ids=[
        "new",
        "changed",
        "asked for",
        "asked for by its other name",
        "sent back after it was saved",
        "sent back as it was",
        "a new one beside it",
        "removed",
        "no tags",
        "no section",
    ],
)
def test_which_tag_budgets_somebody_saved(organization, sent, before, held, holds):
    if held:
        AgentccHeldRequestTags.objects.create(organization=organization, tags=held)

    stored = save_tag_budgets(organization, sent, before)

    # The mark stands apart: the release before refuses a budget that has it.
    assert "request" not in str(stored)
    assert set(_held(organization)) == {*holds, *held}
    in_force = with_request_tags(AgentccOrgConfig(organization=organization), stored)
    marked = [
        name
        for name, entry in ((in_force or {}).get("tags") or {}).items()
        if entry.get("request_tags") is True
    ]
    assert marked == holds


def _held(organization):
    row = AgentccHeldRequestTags.objects.filter(organization=organization).first()
    return row.tags if row else []


@pytest.fixture
def old_budget(organization):
    with (
        patch("agentcc.services.config_push._assemble_providers", return_value={}),
        patch("agentcc.views.gateway.push_org_config", return_value=True),
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ),
    ):
        yield AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True, budgets=_tags(OLD)
        )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )


def _sent(organization):
    """The tag budgets as the gateway gets them."""
    payload = _build_payload(str(organization.pk), _active(organization))
    return payload["budgets"]["tags"]


def _waiting(auth_client):
    return auth_client.get(READ).json()["result"]["waiting_tag_budgets"]


def test_only_a_save_of_the_budget_itself_marks_it(
    auth_client, organization, old_budget
):
    def save(url, **sections):
        reply = auth_client.post(url, sections, format="json")
        assert reply.status_code == 200, reply.content

    save(UPDATE, budgets={"org_limit": 50})
    save(UPDATE, tool_policy={"enabled": False})
    save(VERSIONS, budgets={"org_limit": 60, **_tags(OLD)})
    assert _held(organization) == []
    assert _waiting(auth_client) == [TAG]
    assert "request_tags" not in _sent(organization)[TAG]

    save(UPDATE, budgets={"tags": {TAG: {"request_tags": True}}})
    assert _active(organization).budgets["tags"] == {TAG: OLD}
    assert _waiting(auth_client) == []
    assert _sent(organization)[TAG]["request_tags"] is True

    # An older version neither starts a budget nor stops one.
    auth_client.post(f"{VERSIONS}{old_budget.pk}/activate/")
    assert _active(organization).pk == old_budget.pk
    assert _sent(organization)[TAG]["request_tags"] is True

    # One that was removed comes back with an older version as it was.
    save(UPDATE, budgets={"tags": {TAG: None}})
    assert not _active(organization).budgets.get("tags")
    auth_client.post(f"{VERSIONS}{old_budget.pk}/activate/")
    assert _waiting(auth_client) == []
    assert _sent(organization)[TAG]["request_tags"] is True


def test_the_marks_of_removed_budgets_do_not_grow_without_end(organization):
    with patch("agentcc.services.request_tag_budgets.REMOVED_KEPT", 2):
        for day in ("day:1", "day:2", "day:3", "day:4"):
            before = {"tags": dict.fromkeys(_held(organization)[-1:], OLD)}
            save_tag_budgets(organization, {"tags": {day: OLD}}, before)

    assert _held(organization) == ["day:2", "day:3", "day:4"]


@pytest.mark.parametrize("route", ["update-config", "org-configs", "the writer"])
def test_a_changed_limit_marks_it_on_every_route(
    auth_client, organization, old_budget, route
):
    changed = {TAG: {**OLD, "limit": 7}}
    if route == "the writer":
        write_config_version(
            organization, {"budgets": {"tags": changed}}, push=lambda config: True
        )
    else:
        url = UPDATE if route == "update-config" else VERSIONS
        reply = auth_client.post(url, {"budgets": {"tags": changed}}, format="json")
        assert reply.status_code == 200, reply.content

    assert _active(organization).budgets["tags"] == changed
    assert _sent(organization)[TAG]["request_tags"] is True


def test_a_budget_that_only_warns_waits_for_nothing(
    auth_client, organization, old_budget
):
    old_budget.budgets = {
        "tags": {
            TAG: {"limit": 5, "hard": False},
            "season:summer": {"limit": 5, "action": "warn"},
            "season:spring": {"limit": 5, "action": "throttle"},
            "season:autumn": {"limit": 5},
        }
    }
    old_budget.save(update_fields=["budgets"])
    assert _waiting(auth_client) == ["season:autumn", "season:spring"]


class _OlderGateway:
    """Refuses the settings for a name that it does not know, as the release before."""

    def __init__(self, knows=False, error=None):
        self.knows, self.error, self.sent = knows, error, []

    def set_org_config(self, org_id, payload):
        self.sent.append(payload["budgets"]["tags"][TAG])
        if self.error is not None:
            raise self.error
        if not self.knows and "request_tags" in self.sent[-1]:
            raise GatewayClientError(
                'Gateway returned 400: {"error":{"code":"invalid_config","message":'
                '"unknown field \\"request_tags\\""}}',
                status_code=400,
            )
        return {"applied": True}


def _pushed(organization, gateway):
    with (
        patch("agentcc.services.config_push.get_gateway_client", return_value=gateway),
        patch("agentcc.services.config_push._assemble_providers", return_value={}),
    ):
        return push_org_config(str(organization.pk), _active(organization))


def test_an_older_gateway_gets_the_settings_without_the_mark(organization, old_budget):
    AgentccHeldRequestTags.objects.create(organization=organization, tags=[TAG])

    older = _OlderGateway()
    assert _pushed(organization, older) is True
    assert ["request_tags" in entry for entry in older.sent] == [True, False]
    assert older_gateway_note(organization.pk) == {"gateway_warning": OLDER_GATEWAY}

    newer = _OlderGateway(knows=True)
    assert _pushed(organization, newer) is True
    assert ["request_tags" in entry for entry in newer.sent] == [True]
    assert older_gateway_note(organization.pk) == {}

    # Refused for something else, or away: nothing is sent a second time.
    for error in (
        GatewayClientError("Gateway returned 400: no such model", status_code=400),
        GatewayClientError("Cannot connect to gateway"),
    ):
        away = _OlderGateway(error=error)
        assert _pushed(organization, away) is False
        assert len(away.sent) == 1


ALONE = {"limit": 0, "per_model": {"gpt-4o": 5}}


class _StrictGateway:
    """Refuses the whole settings for the first name in a budget that it does not know."""

    def __init__(self):
        self.sent = []

    def set_org_config(self, org_id, payload):
        self.sent.append(payload)
        budgets = payload["budgets"]
        for level in ("keys", "tags", "teams", "users"):
            for entry in budgets.get(level, {}).values():
                if unknown := set(entry) - {"limit", "hard", "per_model"}:
                    raise GatewayClientError(
                        f'Gateway returned 400: unknown field "{min(unknown)}"',
                        status_code=400,
                    )
        return {"applied": True}


@pytest.mark.parametrize("name", ["per_model_alone", "perModelAlone"])
@pytest.mark.parametrize("level", ["teams", "users", "keys", "tags"])
def test_an_older_gateway_gets_model_limits_without_their_field(level, name):
    org_id = f"org-{level}-{name}"
    payload = {
        "budgets": {"org_limit": 5, level: {"alice": {**ALONE, name: True}}},
        "cache": {"enabled": True},
    }
    gateway = _StrictGateway()

    assert _set_org_config(gateway, org_id, MagicMock(version=1), payload) is True

    assert gateway.sent[1:] == [
        {
            "budgets": {"org_limit": 5, level: {"alice": ALONE}},
            "cache": {"enabled": True},
        }
    ]
    assert older_gateway_note(org_id) == {"gateway_warning": OLDER_GATEWAY}
    remember_older_gateway(org_id, False)


@pytest.mark.parametrize("first", ["tags", "keys"])
def test_an_older_gateway_gets_both_newer_names_out_at_once(first):
    # It names only the first one: the mark of the tag, or the field of the key.
    beside = "keys" if first == "keys" else "users"
    payload = {
        "budgets": {
            "tags": {TAG: ASKED},
            beside: {"alice": {**ALONE, "per_model_alone": True}},
        }
    }
    gateway = _StrictGateway()

    assert _set_org_config(gateway, "org-both", MagicMock(version=1), payload) is True

    assert gateway.sent[1:] == [
        {"budgets": {"tags": {TAG: OLD}, beside: {"alice": ALONE}}}
    ]
    remember_older_gateway("org-both", False)


def test_a_save_says_that_the_gateway_is_older(auth_client, organization, old_budget):
    remember_older_gateway(organization.pk, True)
    result = auth_client.post(
        UPDATE, {"budgets": {"org_limit": 5}}, format="json"
    ).json()["result"]
    assert (result["gateway_synced"], result["gateway_warning"]) == (
        True,
        OLDER_GATEWAY,
    )
    remember_older_gateway(organization.pk, False)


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
    started = "2026-12-26T11:02:00Z"
    tags = {
        TAG: {"period": "monthly", "spent_usd": 1.25},
        "season:summer": {
            "period": "monthly",
            "spent_usd": None,
            "counts_since": started,
        },
        "season:autumn": {"period": "monthly", "spent_usd": None},
        "season:spring": {"period": "daily", "spent_usd": 9},
    }
    with _gateway({"org_id": "x", "tags": tags}) as factory:
        result = auth_client.get(SPEND, {"period": "monthly"}).json()["result"]
    assert result["tag_spend"] == {TAG: 1.25}
    assert result["tag_spend_since"] == {"season:summer": started}
    assert "organization_spend" not in result
    # The rest of the page does not wait for a gateway that is silent.
    assert factory.return_value.get_tag_budgets.call_args.kwargs == {"timeout": 2.0}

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


@pytest.mark.django_db
def test_an_admin_sees_gateway_org_spend_when_unpriced_calls_exceed_logged_cost(
    auth_client, organization
):
    from accounts.models.organization import Organization

    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        budgets={
            "enabled": True,
            "org_limit": {"limit": 50, "on_exceed": "block"},
            "org_period": "monthly",
        },
    )
    org_key = str(organization.id)

    # Zero logged DB cost (only unpriced calls), gateway counted $50.00.
    with _gateway(
        {"org_id": org_key, "org": {"period": "monthly", "spent_usd": 50.0}, "tags": {}}
    ) as factory:
        result = auth_client.get(SPEND, {"period": "monthly"}).json()["result"]
    assert result["orgs"][org_key]["total_spend"] == pytest.approx(50.0)
    assert "tag_spend" not in result
    assert factory.return_value.get_tag_budgets.call_args.kwargs == {"timeout": 2.0}

    # Logged DB cost ($1.44) plus conservative unpriced calls ($254.45 in gateway).
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        request_id="priced-1",
        started_at=timezone.now(),
        status_code=200,
        cost=Decimal("1.44"),
    )
    with _gateway(
        {
            "org_id": org_key,
            "org": {"period": "monthly", "spent_usd": 254.45},
            "tags": {},
        }
    ):
        result = auth_client.get(SPEND, {"period": "monthly"}).json()["result"]
    assert result["orgs"][org_key]["total_spend"] == pytest.approx(254.45)

    # Gateway spend lower than DB (e.g. after restart), different period, or error
    # preserves logged DB spend.
    for answer in (
        {"org_id": org_key, "org": {"period": "monthly", "spent_usd": 0.5}, "tags": {}},
        {"org_id": org_key, "org": {"period": "daily", "spent_usd": 500.0}, "tags": {}},
        GatewayClientError("down", 502),
    ):
        with _gateway(answer):
            result = auth_client.get(SPEND, {"period": "monthly"}).json()["result"]
        assert result["orgs"][org_key]["total_spend"] == pytest.approx(1.44)

    # Filtering to another org never queries the gateway or injects own org spend.
    other_org = Organization.objects.create(name="Other Spend Org")
    with _gateway(
        {"org_id": org_key, "org": {"period": "monthly", "spent_usd": 50.0}, "tags": {}}
    ) as factory:
        result = auth_client.get(
            SPEND, {"period": "monthly", "org_id": str(other_org.id)}
        ).json()["result"]
    assert result["orgs"] == {}
    factory.assert_not_called()


@pytest.mark.django_db
def test_a_member_sees_gateway_org_spend_in_default_workspace(organization, workspace):
    from agentcc.tests.test_spend_summary import _jwt_client, _make_org_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        budgets={"enabled": True, "org_limit": 50, "hard_limit": True},
    )
    member = _make_org_user(
        organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        workspace=workspace,
    )
    client = _jwt_client(member)
    client.defaults["HTTP_X_WORKSPACE_ID"] = str(workspace.pk)
    with _gateway(
        {
            "org_id": str(organization.id),
            "org": {"period": "monthly", "spent_usd": 50.0},
            "tags": {},
        }
    ):
        result = client.get(SPEND, {"period": "monthly"}).json()["result"]
    assert result["orgs"] == {}
    assert "tag_spend" not in result
    assert result["organization_spend"] == pytest.approx(50.0)


@pytest.mark.django_db
def test_admin_token_seed_caller_does_not_query_gateway(organization):
    from rest_framework.test import APIClient

    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        budgets={
            "enabled": True,
            "org_limit": 50,
            "hard_limit": True,
            **_tags(OLD),
        },
    )
    token = "0123456789abcdef0123456789abcdef"
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    with (
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", token),
        patch("agentcc.services.gateway_client.AGENTCC_ADMIN_TOKEN", token),
        _gateway({"org": {"period": "monthly", "spent_usd": 50.0}, "tags": {}}) as gw,
    ):
        reply = client.get(SPEND, {"period": "monthly"})
    assert reply.status_code == 200
    gw.assert_not_called()
