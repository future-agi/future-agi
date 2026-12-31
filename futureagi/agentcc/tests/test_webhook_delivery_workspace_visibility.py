"""Webhook deliveries are read by those who read the log of the same request.

An Owner or Admin reads every delivery of the organization. Anyone else reads
the deliveries of the selected workspace, by the key each request was made with.
The rule is ``limit_webhook_deliveries`` in ``agentcc/request_log_scope.py``.

Deliveries are stored by the gateway's log ingestion, as in production.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models import Organization
from accounts.models.workspace import Workspace
from accounts.tests.personal_keys import session_client_for
from agentcc.models import AgentccAPIKey, AgentccProject
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.tests.test_request_log_workspace_visibility import (
    GLOBAL_ROLES,
    _actor,
    _join,
)
from agentcc.views.webhook_outbound import AgentccWebhookEventViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

EVENTS = "/agentcc/webhook-events/"
LOGS = "/agentcc/request-logs/"
# Deliveries of the requests of each key, by request id.
DEFAULT_ROWS = ["req-default", "req-shared"]
SECOND_ROWS = ["req-project", "req-second"]
# These name no key of the organization.
UNTIED_ROWS = ["batch", "no-key", "stored-before", "test", "unknown-key"]
ALL_ROWS = sorted(DEFAULT_ROWS + SECOND_ROWS + UNTIED_ROWS)


def _key(organization, gateway_key_id, **fields):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id=gateway_key_id,
        name=f"name of {gateway_key_id}",
        **fields,
    )


def _entry(organization, request_id, key_id):
    return {
        "request_id": request_id,
        "model": "gpt-4o-mini",
        "provider": "openai",
        "status_code": 200,
        "total_tokens": 30,
        "auth_key_id": key_id,
        "metadata": {"org_id": str(organization.id)},
    }


def _ingest(organization, *requests):
    with patch("agentcc.services.webhook_delivery.deliver_webhook_events"):
        ingest_request_logs(
            [
                _entry(organization, request_id, key_id)
                for request_id, key_id in requests
            ]
        )


def _name(row):
    """The request a delivery is about, or what else it is."""
    payload = row["payload"]
    return payload.get("request_id") or payload["event"].split(".")[0]


@pytest.fixture
def scope(organization, workspace, user):
    clear_workspace_context()
    second = Workspace.objects.create(
        name="Second delivery workspace", organization=organization, created_by=user
    )
    empty = Workspace.objects.create(
        name="Empty delivery workspace", organization=organization, created_by=user
    )
    project = AgentccProject.no_workspace_objects.create(
        organization=organization, workspace=second, name="Second gateway project"
    )
    _key(organization, "key-shared")
    _key(organization, "key-default", workspace=workspace)
    _key(organization, "key-second", workspace=second)
    _key(organization, "key-project", project=project)
    # A key the gateway has not confirmed yet has no id.
    _key(organization, "")
    webhook = AgentccWebhook.no_workspace_objects.create(
        organization=organization,
        name="deliveries",
        url="https://example.com/webhook",
        events=["request.completed"],
    )
    _ingest(
        organization,
        ("req-shared", "key-shared"),
        ("req-default", "key-default"),
        ("req-second", "key-second"),
        ("req-project", "key-project"),
        ("unknown-key", "cfg_1"),
        ("no-key", ""),
    )
    for event_type, payload in (
        # What v1.68.0 stored: the request without its key.
        (
            "request.completed",
            {
                "event": "request.completed",
                "request_id": "stored-before",
                "model": "gpt-4o-mini",
                "total_tokens": 30,
                "cost": 0.01,
            },
        ),
        ("test", {"event": "test", "webhook_id": str(webhook.id), "message": "Hi"}),
        ("batch.completed", {"event": "batch.completed", "batch_id": "batch-1"}),
    ):
        AgentccWebhookEvent.no_workspace_objects.create(
            organization=organization,
            webhook=webhook,
            event_type=event_type,
            payload=payload,
            status=AgentccWebhookEvent.FAILED,
        )

    other_org = Organization.objects.create(name="Unrelated delivery organization")
    foreign_hook = AgentccWebhook.no_workspace_objects.create(
        organization=other_org,
        name="foreign",
        url="https://example.com/webhook",
        events=["request.completed"],
    )
    AgentccWebhookEvent.no_workspace_objects.create(
        organization=other_org,
        webhook=foreign_hook,
        event_type="request.completed",
        payload={
            "event": "request.completed",
            "request_id": "req-foreign",
            "api_key_id": "key-shared",
        },
    )
    yield SimpleNamespace(
        organization=organization,
        default=workspace,
        second=second,
        empty=empty,
        webhook=webhook,
    )
    clear_workspace_context()


def _member(scope, *workspaces):
    actor, membership = _actor(
        scope.organization, OrganizationRoles.MEMBER, Level.MEMBER
    )
    _join(actor, membership, workspaces)
    return actor


def _listed(client, **params):
    response = client.get(EVENTS, params)
    assert response.status_code == 200, response.content
    return sorted(_name(row) for row in response.json()["result"])


def _event(request_id):
    return AgentccWebhookEvent.no_workspace_objects.get(payload__request_id=request_id)


@pytest.mark.parametrize("role,level", GLOBAL_ROLES)
def test_owner_and_admin_read_every_delivery_in_any_workspace(scope, role, level):
    actor, _ = _actor(scope.organization, role, level)
    for selected in (scope.default, scope.second, scope.empty):
        client = session_client_for(actor, scope.organization, selected)
        assert _listed(client) == ALL_ROWS, selected.name
        stored_before = client.get(f"{EVENTS}{_event('stored-before').id}/")
        assert stored_before.status_code == 200, stored_before.content
        assert client.get(f"{EVENTS}{_event('req-foreign').id}/").status_code == 404


def test_member_of_one_workspace_reads_the_deliveries_of_its_keys(scope):
    client = session_client_for(
        _member(scope, scope.second), scope.organization, scope.second
    )

    assert _listed(client) == SECOND_ROWS
    for request_id in ("req-second", "req-project"):
        response = client.get(f"{EVENTS}{_event(request_id).id}/")
        assert response.status_code == 200, response.content
    for request_id in ("req-shared", "req-default", "stored-before", "no-key"):
        response = client.get(f"{EVENTS}{_event(request_id).id}/")
        assert response.status_code == 404, request_id
    # The other filters keep to the same deliveries.
    assert _listed(client, webhook_id=str(scope.webhook.id)) == SECOND_ROWS
    assert _listed(client, event_type="test") == []


def test_member_of_a_workspace_without_keys_reads_no_delivery(scope):
    client = session_client_for(
        _member(scope, scope.empty), scope.organization, scope.empty
    )

    assert _listed(client) == []


def test_member_of_the_default_workspace_reads_the_requests_its_log_lists(scope):
    client = session_client_for(
        _member(scope, scope.default), scope.organization, scope.default
    )

    assert _listed(client) == DEFAULT_ROWS
    logged = client.get(LOGS, {"limit": 100}).json()["results"]
    assert set(DEFAULT_ROWS) <= {row["request_id"] for row in logged}


def test_member_sends_again_only_a_delivery_of_the_selected_workspace(scope):
    AgentccWebhookEvent.no_workspace_objects.update(status=AgentccWebhookEvent.FAILED)
    client = session_client_for(
        _member(scope, scope.second), scope.organization, scope.second
    )
    own, other = _event("req-second"), _event("req-shared")

    assert client.post(f"{EVENTS}{own.id}/retry/").status_code == 200
    assert client.post(f"{EVENTS}{other.id}/retry/").status_code == 400

    own.refresh_from_db()
    other.refresh_from_db()
    assert own.status == AgentccWebhookEvent.PENDING
    assert other.status == AgentccWebhookEvent.FAILED


def test_a_deleted_key_still_says_whose_its_deliveries_were(scope):
    AgentccAPIKey.no_workspace_objects.get(gateway_key_id="key-second").delete()
    member = _member(scope, scope.default, scope.second)

    second = session_client_for(member, scope.organization, scope.second)
    assert _listed(second) == SECOND_ROWS
    # A live key that took over the id speaks for it.
    _key(scope.organization, "key-second", workspace=scope.default)
    assert _listed(second) == ["req-project"]
    default = session_client_for(member, scope.organization, scope.default)
    assert _listed(default) == sorted([*DEFAULT_ROWS, "req-second"])


@pytest.mark.parametrize("role,level", GLOBAL_ROLES)
def test_a_token_of_one_workspace_reads_that_workspace(scope, role, level):
    actor, _ = _actor(scope.organization, role, level)
    view = AgentccWebhookEventViewSet()
    # An MCP OAuth token is granted for one workspace, whatever the role.
    view.request = SimpleNamespace(
        user=actor,
        organization=scope.organization,
        workspace=scope.second,
        mcp_oauth_scopes=frozenset({"gateway"}),
        query_params={},
    )

    assert sorted(e.payload["request_id"] for e in view.get_queryset()) == SECOND_ROWS


@pytest.mark.parametrize(
    "role,level,expected",
    [
        (OrganizationRoles.OWNER, Level.OWNER, len(ALL_ROWS)),
        (OrganizationRoles.MEMBER, Level.MEMBER, 0),
    ],
)
def test_without_a_workspace_only_the_whole_organization_is_read(
    scope, role, level, expected
):
    actor, _ = _actor(scope.organization, role, level)
    view = AgentccWebhookEventViewSet()
    view.request = SimpleNamespace(
        user=actor, organization=scope.organization, workspace=None, query_params={}
    )

    assert view.get_queryset().count() == expected


def test_member_deliveries_are_read_in_one_query(scope, django_assert_num_queries):
    actor = _member(scope, scope.second)
    view = AgentccWebhookEventViewSet()
    view.request = SimpleNamespace(
        user=actor,
        organization=scope.organization,
        workspace=scope.second,
        query_params={},
    )
    assert not actor.has_global_workspace_access(scope.organization)
    queryset = view.get_queryset()

    with django_assert_num_queries(1):
        assert len(queryset[:100]) == len(SECOND_ROWS)
