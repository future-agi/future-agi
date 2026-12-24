"""Gateway Logs and Analytics keep an organization's request logs for an Owner or Admin.

Gateway ingestion writes request logs (and the counters kept when log storage
is off) with no workspace. With a non-default workspace selected, the shared
viewset scope hid every one of them, so an Owner or Admin saw an empty Logs
page and zeroed analytics. Both viewsets now read through
``OrganizationRequestLogScopeMixin``.

Browser-session authentication is used, as the console does. ``bulk_create``
leaves workspace=NULL, as ingestion does.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.personal_keys import session_client_for
from agentcc.models import AgentccRequestLog, AgentccRequestMetricBucket
from agentcc.models.guardrail_feedback import AgentccGuardrailFeedback
from agentcc.request_log_scope import reads_organization_request_logs
from agentcc.views.analytics import AgentccAnalyticsViewSet
from agentcc.views.request_log import AgentccRequestLogViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

LOGS = "/agentcc/request-logs/"
ANALYTICS = "/agentcc/analytics/"
FEEDBACK = "/agentcc/guardrail-feedback/"
T0 = datetime(2026, 11, 9, 9, 0, tzinfo=UTC)
WINDOW = {
    "start": (T0 - timedelta(hours=1)).isoformat(),
    "end": (T0 + timedelta(hours=1)).isoformat(),
}
KEY_A = "key-scope-a"
KEY_B = "key-scope-b"
GLOBAL_ROLES = (
    (OrganizationRoles.OWNER, Level.OWNER),
    (OrganizationRoles.ADMIN, Level.ADMIN),
)
ORG_ROWS = ["scope-org-a", "scope-org-b"]
ALL_ROWS = ["scope-org-a", "scope-org-b", "scope-second"]
VIEWS = [AgentccRequestLogViewSet, AgentccAnalyticsViewSet]


def _actor(organization, role, level):
    user = User.objects.create_user(
        email=f"request-log-scope-{uuid.uuid4().hex[:8]}@example.test",
        password="test-password",
        organization=organization,
        organization_role=role,
        config={},
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user, organization=organization, role=role, level=level, is_active=True
    )
    return user, membership


def _join(user, membership, workspaces):
    for workspace in workspaces:
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=workspace,
            organization_membership=membership,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )


def _log(organization, request_id, workspace=None, **fields):
    values = {
        "model": "scope-model",
        "provider": "openai",
        "started_at": T0,
        "status_code": 200,
        "latency_ms": 100,
    }
    values.update(fields)
    return AgentccRequestLog(
        organization=organization,
        workspace=workspace,
        request_id=request_id,
        **values,
    )


@pytest.fixture
def scope(organization, workspace, user):
    clear_workspace_context()
    second = Workspace.objects.create(
        name="Second gateway workspace", organization=organization, created_by=user
    )
    empty = Workspace.objects.create(
        name="Empty gateway workspace", organization=organization, created_by=user
    )
    other_org = Organization.objects.create(name="Unrelated gateway organization")
    rows = [
        _log(
            organization,
            "scope-org-a",
            api_key_id=KEY_A,
            total_tokens=30,
            cost=Decimal("0.25"),
            metadata={"application": "org-app"},
        ),
        _log(
            organization,
            "scope-org-b",
            api_key_id=KEY_B,
            total_tokens=60,
            cost=Decimal("0.50"),
        ),
        _log(
            organization,
            "scope-second",
            workspace=second,
            api_key_id=KEY_A,
            total_tokens=90,
            cost=Decimal("1.00"),
            metadata={"application": "second-app"},
        ),
        _log(
            organization,
            "scope-deleted",
            api_key_id=KEY_A,
            total_tokens=1000,
            cost=Decimal("9.00"),
            deleted=True,
            metadata={"application": "deleted-app"},
        ),
        _log(
            other_org,
            "scope-foreign",
            api_key_id=KEY_A,
            total_tokens=1000,
            cost=Decimal("9.00"),
            metadata={"application": "foreign-app"},
        ),
    ]
    AgentccRequestLog.no_workspace_objects.bulk_create(rows)
    by_id = {row.request_id: row for row in rows}
    stored = AgentccRequestLog.no_workspace_objects.get(pk=by_id["scope-org-a"].pk)
    assert stored.workspace_id is None
    yield SimpleNamespace(
        organization=organization,
        other_org=other_org,
        default=workspace,
        second=second,
        empty=empty,
        rows=by_id,
    )
    clear_workspace_context()


def _listed(client, **params):
    response = client.get(LOGS, dict(params, limit=100))
    assert response.status_code == 200, response.content
    return sorted(row["request_id"] for row in response.json()["results"])


def _searched(client):
    response = client.get(f"{LOGS}search/", {"q": "scope-", "limit": 100})
    assert response.status_code == 200, response.content
    return sorted(row["request_id"] for row in response.json()["results"])


def _volume(client):
    response = client.get(f"{LOGS}volume/", dict(WINDOW, granularity="hour"))
    assert response.status_code == 200, response.content
    return sum(point["request_count"] for point in response.json()["result"]["series"])


def _exported(client):
    response = client.get(f"{LOGS}export/", {"export_format": "json"})
    if response.status_code == 400:
        return []
    assert response.status_code == 200, response.content
    body = b"".join(response.streaming_content).decode()
    rows = []
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        rows.extend(parsed if isinstance(parsed, list) else [parsed])
    return sorted(row["request_id"] for row in rows)


def _retrieve_status(client, log):
    return client.get(f"{LOGS}{log.pk}/").status_code


def _applications(client):
    response = client.get(f"{LOGS}metadata-values/")
    assert response.status_code == 200, response.content
    return response.json()["result"]["application"]


def _overview(client, **params):
    response = client.get(f"{ANALYTICS}overview/", dict(WINDOW, **params))
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _usage_count(client, **params):
    response = client.get(
        f"{ANALYTICS}usage-timeseries/", dict(WINDOW, granularity="hour", **params)
    )
    assert response.status_code == 200, response.content
    return sum(point["request_count"] for point in response.json()["result"]["series"])


@pytest.mark.parametrize("role,level", GLOBAL_ROLES)
def test_global_role_reads_org_logs_whichever_workspace_is_selected(scope, role, level):
    actor, _ = _actor(scope.organization, role, level)
    assert actor.has_global_workspace_access(scope.organization)
    # Default -> second -> empty -> default, as a console user switches.
    for selected in (scope.default, scope.second, scope.empty, scope.default):
        client = session_client_for(actor, scope.organization, selected)
        assert _listed(client) == ALL_ROWS, selected.name
        assert _searched(client) == ALL_ROWS, selected.name
        assert _volume(client) == 3, selected.name
        assert _exported(client) == ALL_ROWS, selected.name
        assert _retrieve_status(client, scope.rows["scope-org-a"]) == 200
        assert _applications(client) == ["org-app", "second-app"], selected.name
        # Deleted and other-organization rows stay hidden.
        assert _retrieve_status(client, scope.rows["scope-deleted"]) == 404
        assert _retrieve_status(client, scope.rows["scope-foreign"]) == 404


@pytest.mark.parametrize("role,level", GLOBAL_ROLES)
def test_global_role_analytics_match_logs_with_workspace_selected(scope, role, level):
    actor, _ = _actor(scope.organization, role, level)
    client = session_client_for(actor, scope.organization, scope.second)
    result = _overview(client)
    assert result["total_requests"]["value"] == 3
    assert result["total_tokens"]["value"] == 180
    assert Decimal(str(result["total_cost"]["value"])) == Decimal("1.75")
    assert _usage_count(client) == 3
    # The key drawer's usage panel filters by api_key_id.
    key_a = _overview(client, api_key_id=KEY_A)
    assert key_a["total_requests"]["value"] == 2
    assert key_a["total_tokens"]["value"] == 120
    assert _usage_count(client, api_key_id=KEY_A) == 2
    assert _listed(client, api_key_id=KEY_A) == ["scope-org-a", "scope-second"]


@pytest.mark.parametrize("role,level", GLOBAL_ROLES)
def test_global_role_counts_unstored_request_buckets(scope, role, level):
    AgentccRequestMetricBucket.no_workspace_objects.create(
        organization=scope.organization,
        bucket_start=T0,
        api_key_id=KEY_A,
        model="scope-model",
        provider="openai",
        request_count=5,
        total_tokens=50,
    )
    AgentccRequestMetricBucket.no_workspace_objects.create(
        organization=scope.other_org,
        bucket_start=T0,
        api_key_id=KEY_A,
        model="scope-model",
        provider="openai",
        request_count=100,
        total_tokens=1000,
    )
    actor, _ = _actor(scope.organization, role, level)
    client = session_client_for(actor, scope.organization, scope.second)
    # Three stored logs and five unstored requests; the other org's counters
    # are not counted.
    assert _overview(client)["total_requests"]["value"] == 8


@pytest.mark.parametrize("default_access", [False, True])
def test_workspace_member_keeps_the_selected_workspace_scope(scope, default_access):
    actor, membership = _actor(
        scope.organization, OrganizationRoles.MEMBER, Level.MEMBER
    )
    workspaces = [scope.second] + ([scope.default] if default_access else [])
    _join(actor, membership, workspaces)
    assert not actor.has_global_workspace_access(scope.organization)

    second = session_client_for(actor, scope.organization, scope.second)
    assert _listed(second) == ["scope-second"]
    assert _searched(second) == ["scope-second"]
    assert _volume(second) == 1
    assert _exported(second) == ["scope-second"]
    assert _applications(second) == ["second-app"]
    assert _retrieve_status(second, scope.rows["scope-org-a"]) == 404
    assert _overview(second)["total_requests"]["value"] == 1
    assert _usage_count(second) == 1

    if default_access:
        default = session_client_for(actor, scope.organization, scope.default)
        # The default workspace shows the rows with no workspace, as before.
        assert _listed(default) == ORG_ROWS
        assert _overview(default)["total_requests"]["value"] == 2
        assert _retrieve_status(default, scope.rows["scope-second"]) == 404


def _answer(client, log):
    return client.post(
        FEEDBACK,
        {"request_log": str(log.pk), "check_name": "pii", "feedback": "correct"},
        format="json",
    )


def _answered(client, **params):
    response = client.get(FEEDBACK, params)
    assert response.status_code == 200, response.content
    return sorted(row["request_log"] for row in response.json()["result"])


@pytest.mark.parametrize("role,level", GLOBAL_ROLES)
def test_global_role_answers_guardrail_feedback_on_the_logs_it_reads(
    scope, role, level
):
    actor, _ = _actor(scope.organization, role, level)
    client = session_client_for(actor, scope.organization, scope.empty)
    log = scope.rows["scope-org-a"]
    created = _answer(client, log)
    assert created.status_code == 200, created.content
    # The drawer reads the reviewer's own answer back, in any workspace.
    for selected in (scope.empty, scope.second, scope.default):
        reader = session_client_for(actor, scope.organization, selected)
        assert _answered(reader, request_log_id=str(log.pk), mine="true") == [
            str(log.pk)
        ], selected.name
    # A second answer replaces the first instead of adding a row.
    assert _answer(client, log).status_code == 200
    rows = AgentccGuardrailFeedback.no_workspace_objects.filter(request_log=log)
    assert rows.count() == 1
    # Logs the caller cannot read cannot be answered.
    for hidden in ("scope-deleted", "scope-foreign"):
        assert _answer(client, scope.rows[hidden]).status_code == 400, hidden
    assert (
        AgentccGuardrailFeedback.no_workspace_objects.exclude(request_log=log).count()
        == 0
    )


def test_workspace_member_reads_only_the_selected_workspace_feedback(scope):
    actor, membership = _actor(
        scope.organization, OrganizationRoles.MEMBER, Level.MEMBER
    )
    _join(actor, membership, [scope.second])
    for request_id in ("scope-org-a", "scope-second"):
        AgentccGuardrailFeedback.no_workspace_objects.create(
            organization=scope.organization,
            request_log=scope.rows[request_id],
            check_name="pii",
            feedback=AgentccGuardrailFeedback.CORRECT,
            created_by=actor,
        )
    client = session_client_for(actor, scope.organization, scope.second)
    assert _answered(client) == [str(scope.rows["scope-second"].pk)]
    # The member can answer about a log of the selected workspace only.
    assert _answer(client, scope.rows["scope-second"]).status_code == 200
    refused = _answer(client, scope.rows["scope-org-a"])
    assert refused.status_code == 400, refused.content


def _direct_request(scope, actor, **overrides):
    request = SimpleNamespace(
        user=actor,
        organization=scope.organization,
        workspace=scope.empty,
        query_params={},
    )
    for name, value in overrides.items():
        setattr(request, name, value)
    return request


def _request_ids(view_class, request):
    view = view_class()
    view.request = request
    return sorted(view.get_queryset().values_list("request_id", flat=True))


@pytest.mark.parametrize("view_class", VIEWS)
@pytest.mark.parametrize("role,level", GLOBAL_ROLES)
def test_global_role_direct_read_keeps_org_and_key_filters(
    scope, view_class, role, level
):
    actor, _ = _actor(scope.organization, role, level)
    request = _direct_request(scope, actor)
    assert _request_ids(view_class, request) == ALL_ROWS
    if view_class is AgentccAnalyticsViewSet:
        request.query_params = {"api_key_id": KEY_A}
        assert _request_ids(view_class, request) == ["scope-org-a", "scope-second"]


@pytest.mark.parametrize("view_class", VIEWS)
@pytest.mark.parametrize("role,level", GLOBAL_ROLES)
@pytest.mark.parametrize(
    "boundary",
    [
        "marked-no-workspace-access",
        "bound-no-workspace-access",
        "organization-cleared",
        "workspace-of-other-org",
        "inactive-membership",
        "anonymous",
        "workspace-bound-key",
        "mcp-oauth-token",
        "mcp-oauth-token-without-groups",
    ],
)
def test_global_role_widening_respects_request_scope_guards(
    scope, view_class, role, level, boundary
):
    actor, membership = _actor(scope.organization, role, level)
    # A workspace with no rows of its own: anything returned would be the
    # organization-wide widening applied past a guard.
    request = _direct_request(scope, actor)
    if boundary == "marked-no-workspace-access":
        request.no_workspace_access = True
    elif boundary == "bound-no-workspace-access":
        set_workspace_context(
            workspace=None,
            organization=scope.organization,
            user=actor,
            no_workspace_access=True,
        )
    elif boundary == "organization-cleared":
        request.organization = None
    elif boundary == "workspace-of-other-org":
        request.workspace = Workspace.objects.create(
            name="Foreign workspace",
            organization=scope.other_org,
            created_by=actor,
        )
    elif boundary == "inactive-membership":
        membership.is_active = False
        membership.save(update_fields=["is_active"])
    elif boundary == "anonymous":
        request.user = AnonymousUser()
    elif boundary == "workspace-bound-key":
        # A key limited to one workspace acts only there, whatever its
        # owner's role.
        request.org_api_key = SimpleNamespace(type="user", workspace_id=scope.empty.pk)
    elif boundary == "mcp-oauth-token":
        request.mcp_oauth_scopes = frozenset({"gateway"})
    elif boundary == "mcp-oauth-token-without-groups":
        # An empty grant is still an OAuth token.
        request.mcp_oauth_scopes = frozenset()
    try:
        assert not reads_organization_request_logs(request)
        assert _request_ids(view_class, request) == []
    finally:
        clear_workspace_context()


@pytest.mark.parametrize("role,level", GLOBAL_ROLES)
def test_organization_system_key_reads_like_a_session(scope, role, level):
    actor, _ = _actor(scope.organization, role, level)
    request = _direct_request(
        scope,
        actor,
        org_api_key=SimpleNamespace(type="system", workspace_id=scope.empty.pk),
    )
    assert reads_organization_request_logs(request)


@pytest.mark.parametrize("view_class", VIEWS)
@pytest.mark.parametrize(
    "actor_kind,expected",
    [
        ("owner", ALL_ROWS),
        ("admin", ALL_ROWS),
        ("member-second", []),
    ],
)
def test_no_workspace_selected_keeps_the_shared_scope(
    scope, view_class, actor_kind, expected
):
    roles = {
        "owner": (OrganizationRoles.OWNER, Level.OWNER),
        "admin": (OrganizationRoles.ADMIN, Level.ADMIN),
    }
    role, level = roles.get(actor_kind, (OrganizationRoles.MEMBER, Level.MEMBER))
    actor, membership = _actor(scope.organization, role, level)
    if actor_kind == "member-second":
        _join(actor, membership, [scope.second])
    request = _direct_request(scope, actor, workspace=None)
    assert not reads_organization_request_logs(request)
    # Without a workspace the shared mixin decides: an Owner or Admin reads
    # the organization, anyone else reads nothing.
    assert _request_ids(view_class, request) == expected


@pytest.mark.parametrize(
    ("role", "level", "whole_run"),
    [
        (OrganizationRoles.OWNER, Level.OWNER, True),
        (OrganizationRoles.ADMIN, Level.ADMIN, True),
        (OrganizationRoles.MEMBER, Level.MEMBER, False),
        (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER, False),
    ],
)
def test_a_run_holds_only_the_requests_logs_lists(scope, role, level, whole_run):
    """The runs list and a run's page read the rows Logs reads, for each role."""
    actor, membership = _actor(scope.organization, role, level)
    if not whole_run:
        _join(actor, membership, [scope.second])
    for row in scope.rows.values():
        row.metadata = {"gateway_log": {"agent": {"run_id": "run-1"}}}
    AgentccRequestLog.no_workspace_objects.bulk_update(
        scope.rows.values(), ["metadata"]
    )
    client = session_client_for(actor, scope.organization, scope.second)
    expected = ALL_ROWS if whole_run else ["scope-second"]
    assert _listed(client) == expected
    assert _listed(client, run_id="run-1") == expected
    response = client.get(f"{LOGS}runs/", WINDOW)
    assert response.status_code == 200, response.content
    [run] = response.json()["results"]
    assert run["request_count"] == len(expected)
