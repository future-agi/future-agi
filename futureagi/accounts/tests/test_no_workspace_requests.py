"""Requests below organization Admin without a workspace are refused.

Every request here goes through the real middleware and the real bearer
authentication with an SSO (SAML) sign-in. A Member or Viewer with no
workspace membership is refused on every method, except a short list of
account paths. An organization Admin with no workspace, and a Member with a
workspace, are unchanged. All data here is synthetic.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth.tokens import default_token_generator
from django.db import DatabaseError
from django.test import RequestFactory
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.test import APIClient

from accounts.authentication import (
    NO_WORKSPACE_CODE,
    NO_WORKSPACE_DENIED,
    WORKSPACE_WRITE_DENIED,
    APIKeyAuthentication,
    generate_encrypted_message,
)
from accounts.models import OrgApiKey
from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
from tracer.models.shared_link import (
    AccessType,
    ResourceType,
    SharedLink,
    SharedLinkAccess,
)

pytestmark = pytest.mark.django_db

BELOW_ADMIN = ["member_no_workspace", "viewer_no_workspace"]
# The write check's message for a Member with no workspace; authentication.py
# writes it inline (no constant), so it is copied here exactly.
MEMBER_NO_WORKSPACE_WRITE_DENIED = (
    "Ask an admin to add you to a workspace before making changes."
)


@pytest.fixture(autouse=True)
def _clean_context(monkeypatch, settings):
    # Licence gates are not what these tests check.
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)
    # The test settings leave the workspace context middleware out; these
    # requests run with it, after the authentication middleware as in
    # production.
    settings.MIDDLEWARE = [
        *settings.MIDDLEWARE,
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
    ]
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture
def creator():
    """Creates the rows here; belongs to another organization."""
    elsewhere = Organization.objects.create(name=f"Creator {uuid.uuid4().hex[:6]}")
    return User.objects.create_user(
        email=f"creator-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="synthetic-pass-123",
        name="creator",
        organization=elsewhere,
        organization_role=OrganizationRoles.OWNER,
    )


@pytest.fixture
def team(organization, creator):
    # No default workspace, so a caller with no membership resolves none.
    return Workspace.no_workspace_objects.create(
        name=f"Team {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )


@pytest.fixture
def identity_provider(organization):
    from saml2_auth.models import SAMLMetadataModel

    return SAMLMetadataModel.objects.create(
        id=str(uuid.uuid4()),
        organization=organization,
        is_enabled=True,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=str(uuid.uuid4()),
    )


@pytest.fixture
def rows(organization, team):
    """One synthetic row per surface, all in ``team``."""
    agent = AgentDefinition.objects.create(
        agent_name="Synthetic agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+10000000000",
        inbound=True,
        description="Synthetic",
        organization=organization,
        workspace=team,
        languages=["en"],
    )
    run_test = RunTest.objects.create(
        name="Synthetic run",
        organization=organization,
        workspace=team,
        agent_definition=agent,
    )
    # A template with no version.
    prompt = PromptTemplate.no_workspace_objects.create(
        name="Synthetic prompt",
        organization=organization,
        workspace=team,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Synthetic dataset",
        organization=organization,
        workspace=team,
    )
    project = Project.no_workspace_objects.create(
        name="Synthetic observe project",
        organization=organization,
        workspace=team,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    eval_template = EvalTemplate.objects.create(
        name="Synthetic eval", organization=organization, workspace=team, config={}
    )
    queue = AnnotationQueue.objects.create(
        name="Synthetic queue", organization=organization, workspace=team
    )
    item = QueueItem.objects.create(
        queue=queue,
        source_type="dataset_row",
        organization=organization,
        workspace=team,
    )
    return {
        "agent": agent,
        "run_test": run_test,
        "prompt": prompt,
        "dataset": dataset,
        "project": project,
        "eval_template": eval_template,
        "queue": queue,
        "item": item,
    }


def _org_only_user(organization, level, role):
    user = User.objects.create_user(
        email=f"no-ws-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="synthetic-pass-123",
        name="no-workspace",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    return user


def _caller(kind, organization, team):
    if kind == "admin_no_workspace":
        return _org_only_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
    if kind == "viewer_no_workspace":
        return _org_only_user(
            organization, Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY
        )
    if kind == "member_with_workspace":
        return _make_workspace_user(
            organization,
            team,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
            prefix="with-workspace",
        )
    return _org_only_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)


def _sso_bearer(user, identity_provider):
    """An access token in the shape the SAML sign-in stores."""
    row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=user.organization,
        origin_idp=identity_provider,
        # A new identity provider starts at generation 1.
        origin_idp_generation=1,
    )
    return generate_encrypted_message({"user_id": str(user.id), "id": str(row.id)})


def _client(user, identity_provider, *, raise_errors=True):
    # A view error fails the test, except where a caller passes
    # raise_errors=False for a view that needs ClickHouse in tests.
    client = APIClient()
    client.raise_request_exception = raise_errors
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {_sso_bearer(user, identity_provider)}",
        HTTP_X_ORGANIZATION_ID=str(user.organization_id),
    )
    return client


def _send(client, method, path):
    if method == "post":
        return client.post(path, {}, format="json")
    return client.get(path)


def _refused(response):
    """The no-workspace refusal: exactly 403, its fixed message and code."""
    data = getattr(response, "data", None)
    return (
        response.status_code == 403
        and isinstance(data, dict)
        and str(data.get("detail")) == NO_WORKSPACE_DENIED
        and str(data.get("message")) == NO_WORKSPACE_DENIED
        and data.get("code") == NO_WORKSPACE_CODE
    )


def _assert_refused_without_data(response, rows, path):
    assert response.status_code == 403, (path, response.status_code, response.content)
    assert _refused(response), (path, response.content)
    # The envelope carries the fixed message only.
    assert response.data.get("result") == NO_WORKSPACE_DENIED, (path, response.data)
    body = response.content.decode()
    for row_id in _row_ids(rows):
        assert row_id not in body, path


def _surfaces(rows):
    """Each surface and its requests, as (method, path)."""
    missing = uuid.uuid4()
    queue = rows["queue"].id
    prompt = rows["prompt"].id
    eval_template = rows["eval_template"].id
    # The automation rules of a named queue.
    rules = f"/model-hub/annotation-queues/{queue}/automation-rules/"
    return {
        "traces_spans_sessions": [
            ("get", "/tracer/project/"),
            ("get", f"/tracer/project/{rows['project'].id}/"),
            ("get", "/tracer/trace/"),
            ("get", f"/tracer/trace/{missing}/"),
            ("get", "/tracer/observation-span/"),
            ("get", "/tracer/trace-session/"),
        ],
        "datasets": [
            ("get", "/model-hub/develops/get-datasets/"),
            ("get", f"/model-hub/develops/{rows['dataset'].id}/get-dataset-table/"),
            ("get", "/model-hub/feedback/"),
        ],
        "eval_templates": [
            ("post", "/model-hub/eval-templates/list/"),
            ("post", "/model-hub/get-eval-templates"),
            ("post", "/model-hub/get-eval-template-names"),
            ("get", f"/model-hub/eval-templates/{eval_template}/detail/"),
            ("get", f"/model-hub/eval-templates/{eval_template}/versions/"),
        ],
        "prompt_templates_and_versions": [
            ("get", "/model-hub/prompt-templates/"),
            ("get", f"/model-hub/prompt-templates/{prompt}/"),
            ("get", f"/model-hub/prompt-history-executions/?template_id={prompt}"),
            ("get", "/model-hub/prompt-executions/"),
        ],
        "simulation_runs_agents_calls": [
            ("get", "/simulate/run-tests/"),
            ("get", f"/simulate/run-tests/{rows['run_test'].id}/"),
            ("get", "/simulate/agent-definitions/"),
            ("get", f"/simulate/agent-definitions/{rows['agent'].id}/"),
            ("get", f"/simulate/v3/test-executions/{missing}/calls/"),
            ("get", f"/simulate/v3/call-executions/{missing}/"),
        ],
        "annotations": [
            ("get", "/model-hub/annotations/"),
            ("get", "/tracer/trace-annotation/"),
            ("get", "/model-hub/annotation-queues/"),
            ("get", f"/model-hub/annotation-queues/{queue}/items/"),
            ("get", rules),
            ("get", f"{rules}{missing}/"),
        ],
        "monitors": [
            ("get", "/tracer/user-alerts/"),
            ("get", "/tracer/user-alert-logs/"),
        ],
    }


SURFACES = [
    "traces_spans_sessions",
    "datasets",
    "eval_templates",
    "prompt_templates_and_versions",
    "simulation_runs_agents_calls",
    "annotations",
    "monitors",
]


def _row_ids(rows):
    return [str(row.id) for row in rows.values()]


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_below_admin_without_a_workspace_is_refused(
    kind, surface, organization, team, identity_provider, rows
):
    client = _client(_caller(kind, organization, team), identity_provider)

    for method, path in _surfaces(rows)[surface]:
        _assert_refused_without_data(_send(client, method, path), rows, path)


def _more_reads(rows):
    """Eval list and name picker, eval template detail and versions, a named
    queue's automation rules, and dataset feedback, as (method, path)."""
    template = rows["eval_template"].id
    rules = f"/model-hub/annotation-queues/{rows['queue'].id}/automation-rules/"
    return {
        "eval_list_and_names": [
            ("post", "/model-hub/eval-templates/list/"),
            ("post", "/model-hub/get-eval-template-names"),
        ],
        "eval_template_detail_and_versions": [
            ("get", f"/model-hub/eval-templates/{template}/detail/"),
            ("get", f"/model-hub/eval-templates/{template}/versions/"),
        ],
        "queue_automation_rules": [
            ("get", rules),
            ("get", f"{rules}{uuid.uuid4()}/"),
        ],
        "dataset_feedback": [("get", "/model-hub/feedback/")],
    }


@pytest.mark.parametrize(
    "group",
    [
        "eval_list_and_names",
        "eval_template_detail_and_versions",
        "queue_automation_rules",
        "dataset_feedback",
    ],
)
@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_eval_rule_and_feedback_reads_are_refused(
    kind, group, organization, team, identity_provider, rows
):
    client = _client(_caller(kind, organization, team), identity_provider)

    for method, path in _more_reads(rows)[group]:
        _assert_refused_without_data(_send(client, method, path), rows, path)


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_a_refused_prompt_retrieve_writes_no_draft(
    kind, organization, team, identity_provider, rows
):
    prompt = rows["prompt"]
    client = _client(_caller(kind, organization, team), identity_provider)

    path = f"/model-hub/prompt-templates/{prompt.id}/"
    _assert_refused_without_data(client.get(path), rows, path)
    assert not PromptVersion.no_workspace_objects.filter(
        original_template_id=prompt.id
    ).exists()


@pytest.mark.parametrize("action", ["skip", "release", "complete"])
@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_a_refused_queue_item_write_changes_nothing(
    kind, action, organization, team, identity_provider, rows
):
    item = rows["item"]
    before = QueueItem.no_workspace_objects.filter(pk=item.pk).values().get()
    client = _client(_caller(kind, organization, team), identity_provider)

    path = f"/model-hub/annotation-queues/{rows['queue'].id}/items/{item.id}/{action}/"
    _assert_refused_without_data(client.post(path, {}, format="json"), rows, path)
    after = QueueItem.no_workspace_objects.filter(pk=item.pk).values().get()
    assert after == before


# Each account path below is answered by its own view for a Member or Viewer
# with no workspace, with that view's usual status and only the caller's data.


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_user_info_answers_with_no_workspace(
    kind, organization, team, identity_provider
):
    caller = _caller(kind, organization, team)

    body = _user_info(_client(caller, identity_provider))

    assert body["email"] == caller.email
    assert body["organization"]["id"] == str(organization.id)
    assert _offers_no_workspace(body), body


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_profile_details_answer_with_no_workspace(
    kind, organization, team, identity_provider
):
    caller = _caller(kind, organization, team)

    response = _client(caller, identity_provider).get(
        "/accounts/get-user-profile-details/"
    )

    assert response.status_code == 200, response.content
    assert response.json()["email"] == caller.email


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_organization_list_shows_only_the_callers_organization(
    kind, organization, team, identity_provider
):
    Organization.objects.create(name=f"Elsewhere {uuid.uuid4().hex[:6]}")
    caller = _caller(kind, organization, team)

    response = _client(caller, identity_provider).get("/accounts/organizations/")

    assert response.status_code == 200, response.content
    listed = response.json()["result"]["organizations"]
    assert [entry["id"] for entry in listed] == [str(organization.id)]


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_workspace_list_is_empty_with_no_workspace(
    kind, organization, team, identity_provider
):
    caller = _caller(kind, organization, team)

    response = _client(caller, identity_provider).get("/accounts/workspace/list/")

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["count"] == 0, body
    assert body["results"] == []
    assert str(team.id) not in response.content.decode()


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_switching_to_a_workspace_without_a_seat_is_refused_by_the_view(
    kind, organization, team, identity_provider
):
    caller = _caller(kind, organization, team)
    before = User.objects.values_list("config", flat=True).get(pk=caller.pk)

    response = _client(caller, identity_provider).post(
        "/accounts/workspace/switch/",
        {"new_workspace_id": str(team.id)},
        format="json",
    )

    # The switch view's own refusal, not the no-workspace one.
    assert response.status_code == 403, response.content
    assert not _refused(response), response.content
    assert not _active_seats(caller).exists()
    after = User.objects.values_list("config", flat=True).get(pk=caller.pk)
    assert after == before


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_second_factor_status_answers_with_no_workspace(
    kind, organization, team, identity_provider
):
    caller = _caller(kind, organization, team)

    response = _client(caller, identity_provider).get("/accounts/2fa/status/")

    assert response.status_code == 200, response.content
    assert response.json()["two_factor_enabled"] is False


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_logout_ends_the_session_with_no_workspace(
    kind, organization, team, identity_provider
):
    client = _client(_caller(kind, organization, team), identity_provider)

    response = client.post("/accounts/logout/", {}, format="json")

    assert response.status_code == 200, response.content
    assert client.get("/accounts/user-info/").status_code == 401


def _user_row(user):
    return User.objects.filter(pk=user.pk).values().get()


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_first_run_role_and_goals_answer_with_no_workspace(
    kind, organization, team, identity_provider
):
    caller = _caller(kind, organization, team)
    client = _client(caller, identity_provider)
    before = _user_row(caller)
    workspaces_before = Workspace.no_workspace_objects.count()

    read = client.get("/accounts/onboarding/")
    saved = client.post(
        "/accounts/onboarding/",
        {"role": "Data Scientist", "goals": ["Evaluations"]},
        format="json",
    )

    assert read.status_code == 200, read.content
    assert read.json()["result"]["completed"] is False
    assert saved.status_code == 200, saved.content
    after = _user_row(caller)
    changed = {field for field in before if before[field] != after[field]}
    assert changed <= {"role", "goals", "config"}, changed
    assert (after["role"], after["goals"]) == ("Data Scientist", ["Evaluations"])
    config_changes = {
        key
        for key in set(before["config"] or {}) | set(after["config"] or {})
        if (before["config"] or {}).get(key) != (after["config"] or {}).get(key)
    }
    assert config_changes == {"onboarding_completed_at"}
    # Nothing outside the caller's own row: no seat and no workspace.
    assert not _active_seats(caller).exists()
    assert Workspace.no_workspace_objects.count() == workspaces_before


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_the_full_name_update_stays_refused_with_no_workspace(
    kind, organization, team, identity_provider
):
    caller = _caller(kind, organization, team)
    before = _user_row(caller)

    response = _client(caller, identity_provider).post(
        "/accounts/update-user-full-name/", {"name": "Synthetic Name"}, format="json"
    )

    assert _refused(response), response.content
    assert _user_row(caller) == before


def test_public_config_answers_with_no_workspace(organization, team, identity_provider):
    caller = _caller("member_no_workspace", organization, team)

    signed_in = _client(caller, identity_provider).get("/accounts/config/")
    anonymous = APIClient().get("/accounts/config/")

    assert signed_in.status_code == anonymous.status_code == 200
    assert signed_in.json() == anonymous.json()


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_writes_to_the_organization_list_meet_the_write_check(
    kind, method, organization, team, identity_provider
):
    caller = _caller(kind, organization, team)
    before = User.objects.values_list("config", flat=True).get(pk=caller.pk)

    response = getattr(_client(caller, identity_provider), method)(
        "/accounts/organizations/",
        {"organization_id": str(organization.id)},
        format="json",
    )

    # Refused by the write check, which runs before the account-path list,
    # with that check's own message for the caller's role.
    expected = (
        MEMBER_NO_WORKSPACE_WRITE_DENIED
        if kind == "member_no_workspace"
        else WORKSPACE_WRITE_DENIED
    )
    assert response.status_code == 403, response.content
    assert str(response.data["detail"]) == expected, response.content
    assert response.data["code"] != NO_WORKSPACE_CODE, response.content
    after = User.objects.values_list("config", flat=True).get(pk=caller.pk)
    assert after == before


# What an organization Admin with no workspace, and a Member with a workspace,
# get from each surface:
#   ROWS: 200 with the synthetic row (read from the view: PostgreSQL only).
#   OK: 200 (PostgreSQL only; nothing synthetic to list).
#   CLICKHOUSE: the view's module reads ClickHouse, which the test settings do
#     not serve; only "not 403 and not the no-workspace refusal" is asserted,
#     and a view error does not fail the test.
#   NOT_READ: PostgreSQL views whose no-data answer was not read for this
#     test (they need parameters or table structure the synthetic data does
#     not have); asserted as for CLICKHOUSE.
#   QUEUE_ROLE: the view applies its own queue-role check, which may refuse a
#     caller who is not on the queue, so only "not the no-workspace refusal"
#     is asserted.
ROWS, OK, CLICKHOUSE, NOT_READ, QUEUE_ROLE = (
    "rows",
    "ok",
    "clickhouse",
    "not_read",
    "queue_role",
)


def _compat_requests(rows):
    """(method, path, expectation, row key) for every refused surface."""
    missing = uuid.uuid4()
    queue = rows["queue"].id
    prompt = rows["prompt"].id
    template = rows["eval_template"].id
    rules = f"/model-hub/annotation-queues/{queue}/automation-rules/"
    return [
        ("get", "/tracer/project/", ROWS, "project"),
        ("get", f"/tracer/project/{rows['project'].id}/", ROWS, "project"),
        ("get", "/tracer/trace/", CLICKHOUSE, None),
        ("get", f"/tracer/trace/{missing}/", CLICKHOUSE, None),
        ("get", "/tracer/observation-span/", CLICKHOUSE, None),
        ("get", "/tracer/trace-session/", CLICKHOUSE, None),
        ("get", "/model-hub/develops/get-datasets/", ROWS, "dataset"),
        (
            "get",
            f"/model-hub/develops/{rows['dataset'].id}/get-dataset-table/",
            NOT_READ,
            None,
        ),
        ("get", "/model-hub/feedback/", NOT_READ, None),
        # The list adds 30-day metrics.
        ("post", "/model-hub/eval-templates/list/", CLICKHOUSE, None),
        ("post", "/model-hub/get-eval-templates", NOT_READ, None),
        ("post", "/model-hub/get-eval-template-names", NOT_READ, None),
        ("get", f"/model-hub/eval-templates/{template}/detail/", ROWS, "eval_template"),
        ("get", f"/model-hub/eval-templates/{template}/versions/", NOT_READ, None),
        ("get", "/model-hub/prompt-templates/", ROWS, "prompt"),
        ("get", f"/model-hub/prompt-templates/{prompt}/", NOT_READ, None),
        (
            "get",
            f"/model-hub/prompt-history-executions/?template_id={prompt}",
            NOT_READ,
            None,
        ),
        ("get", "/model-hub/prompt-executions/?send_all=true", ROWS, "prompt"),
        ("get", "/simulate/run-tests/", ROWS, "run_test"),
        ("get", f"/simulate/run-tests/{rows['run_test'].id}/", ROWS, "run_test"),
        ("get", "/simulate/agent-definitions/", ROWS, "agent"),
        ("get", f"/simulate/agent-definitions/{rows['agent'].id}/", ROWS, "agent"),
        ("get", f"/simulate/v3/test-executions/{missing}/calls/", NOT_READ, None),
        ("get", f"/simulate/v3/call-executions/{missing}/", NOT_READ, None),
        ("get", "/model-hub/annotations/", OK, None),
        ("get", "/tracer/trace-annotation/", CLICKHOUSE, None),
        ("get", "/model-hub/annotation-queues/", QUEUE_ROLE, None),
        ("get", f"/model-hub/annotation-queues/{queue}/items/", QUEUE_ROLE, None),
        ("get", rules, QUEUE_ROLE, None),
        ("get", f"{rules}{missing}/", QUEUE_ROLE, None),
        ("get", "/tracer/user-alerts/", NOT_READ, None),
        ("get", "/tracer/user-alert-logs/", NOT_READ, None),
    ]


@pytest.mark.parametrize("kind", ["admin_no_workspace", "member_with_workspace"])
def test_admin_and_workspace_member_get_their_rows(
    kind, organization, team, identity_provider, rows
):
    caller = _caller(kind, organization, team)
    strict = _client(caller, identity_provider)
    lenient = _client(caller, identity_provider, raise_errors=False)

    for method, path, expectation, key in _compat_requests(rows):
        client = strict if expectation in (ROWS, OK) else lenient
        response = _send(client, method, path)

        assert not _refused(response), (path, response.content)
        if expectation in (ROWS, OK):
            assert response.status_code == 200, (path, response.content)
        if expectation == ROWS:
            assert str(rows[key].id) in response.content.decode(), path
        if expectation in (CLICKHOUSE, NOT_READ):
            assert response.status_code != 403, (path, response.content)


@pytest.mark.parametrize("kind", ["admin_no_workspace", "member_with_workspace"])
def test_admin_and_workspace_member_still_read_their_rows(
    kind, organization, team, identity_provider, rows
):
    client = _client(_caller(kind, organization, team), identity_provider)

    response = client.get("/simulate/run-tests/")

    assert response.status_code == 200, response.content
    assert str(rows["run_test"].id) in response.content.decode()


def _switch_to(organization, caller, identity_provider):
    return _client(caller, identity_provider).post(
        "/accounts/organizations/switch/",
        {"organization_id": str(organization.id)},
        format="json",
    )


def _active_seats(user):
    return WorkspaceMembership.no_workspace_objects.filter(user=user, is_active=True)


def _has_default(organization):
    return Workspace.no_workspace_objects.filter(
        organization=organization, is_default=True
    ).exists()


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_switching_organization_adds_no_workspace_below_admin(
    kind, organization, team, identity_provider
):
    caller = _caller(kind, organization, team)
    assert not _has_default(organization)

    response = _switch_to(organization, caller, identity_provider)

    assert response.status_code == 200, response.content
    assert _has_default(organization)
    assert not _active_seats(caller).exists()
    follow_up = _client(caller, identity_provider).get("/tracer/project/")
    assert _refused(follow_up), follow_up.content


def _removed_from_every_workspace(kind, organization, workspaces):
    """A member whose workspace rows were all removed, as workspace member
    removal records it (inactive and deleted)."""
    if kind == "viewer_no_workspace":
        org_role, org_level = OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER
        ws_role = OrganizationRoles.WORKSPACE_VIEWER
        ws_level = Level.WORKSPACE_VIEWER
    else:
        org_role, org_level = OrganizationRoles.MEMBER, Level.MEMBER
        ws_role = OrganizationRoles.WORKSPACE_MEMBER
        ws_level = Level.WORKSPACE_MEMBER
    user = _make_workspace_user(
        organization,
        workspaces[0],
        org_role=org_role,
        org_level=org_level,
        ws_role=ws_role,
        ws_level=ws_level,
        prefix="removed",
    )
    org_seat = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=organization
    )
    for workspace in workspaces[1:]:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": ws_role,
                "level": ws_level,
                "organization_membership": org_seat,
                "is_active": True,
            },
        )
    WorkspaceMembership.no_workspace_objects.filter(user=user).update(
        is_active=False, deleted=True
    )
    return user


@pytest.mark.parametrize("default_exists", [False, True])
@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_a_removed_member_cannot_rejoin_by_switching_organization(
    kind, default_exists, organization, team, creator, identity_provider
):
    workspaces = [team]
    if default_exists:
        workspaces.append(
            Workspace.no_workspace_objects.create(
                name="Default Workspace",
                organization=organization,
                is_default=True,
                is_active=True,
                created_by=creator,
            )
        )
    caller = _removed_from_every_workspace(kind, organization, workspaces)

    response = _switch_to(organization, caller, identity_provider)

    assert response.status_code == 200, response.content
    assert not _active_seats(caller).exists()
    follow_up = _client(caller, identity_provider).get("/tracer/project/")
    assert _refused(follow_up), follow_up.content


def test_switching_organization_still_creates_a_default_workspace_for_an_admin(
    organization, team, identity_provider
):
    admin = _caller("admin_no_workspace", organization, team)
    assert not _has_default(organization)

    response = _switch_to(organization, admin, identity_provider)

    assert response.status_code == 200, response.content
    default = Workspace.no_workspace_objects.get(
        organization=organization, is_default=True
    )
    assert _active_seats(admin).filter(workspace=default).exists()


def _plain_bearer(user):
    """An access token in the shape a password or OAuth sign-in stores."""
    row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    return generate_encrypted_message({"user_id": str(user.id), "id": str(row.id)})


def _unscoped_client(user, credential):
    """A client signed in without SSO: a plain bearer token or the user's key."""
    client = APIClient()
    if credential == "jwt":
        client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {_plain_bearer(user)}",
            HTTP_X_ORGANIZATION_ID=str(user.organization_id),
        )
    else:
        key = OrgApiKey.objects.create(
            name="synthetic key",
            organization=user.organization,
            type="user",
            user=user,
        )
        client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
@pytest.mark.parametrize("default_exists", [False, True])
@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_a_removed_member_is_not_seated_again_on_the_next_request(
    kind, default_exists, credential, organization, team, creator
):
    workspaces = [team]
    if default_exists:
        workspaces.append(
            Workspace.no_workspace_objects.create(
                name="Default Workspace",
                organization=organization,
                is_default=True,
                is_active=True,
                created_by=creator,
            )
        )
    caller = _removed_from_every_workspace(kind, organization, workspaces)

    response = _unscoped_client(caller, credential).get("/tracer/project/")

    assert _refused(response), response.content
    assert not _active_seats(caller).exists()
    assert _has_default(organization) is default_exists


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_a_never_assigned_member_is_still_seated_in_the_default_workspace(
    kind, credential, organization, team
):
    caller = _caller(kind, organization, team)

    response = _unscoped_client(caller, credential).get("/simulate/run-tests/")

    assert response.status_code == 200, response.content
    default = Workspace.no_workspace_objects.get(
        organization=organization, is_default=True
    )
    assert _active_seats(caller).filter(workspace=default).exists()


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_an_admin_with_a_removed_row_is_seated_as_before(
    credential, organization, team
):
    admin = _caller("admin_no_workspace", organization, team)
    org_seat = OrganizationMembership.no_workspace_objects.get(
        user=admin, organization=organization
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=admin,
        workspace=team,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=org_seat,
        is_active=False,
        deleted=True,
    )

    response = _unscoped_client(admin, credential).get("/simulate/run-tests/")

    assert response.status_code == 200, response.content
    default = Workspace.no_workspace_objects.get(
        organization=organization, is_default=True
    )
    assert _active_seats(admin).filter(workspace=default).exists()


WORKSPACE_FIELDS = (
    "default_workspace_id",
    "default_workspace_name",
    "default_workspace_display_name",
    "default_workspace_role",
)


def _default_workspace(organization, creator):
    return Workspace.no_workspace_objects.create(
        name="Default Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=creator,
    )


def _user_info(client):
    response = client.get("/accounts/user-info/")
    assert response.status_code == 200, response.content
    return response.json()


def _offers_no_workspace(body):
    return all(field in body and body[field] is None for field in WORKSPACE_FIELDS)


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_user_info_offers_no_workspace_to_a_removed_member(
    kind, organization, team, creator
):
    default = _default_workspace(organization, creator)
    caller = _removed_from_every_workspace(kind, organization, [team, default])

    body = _user_info(_unscoped_client(caller, "jwt"))

    assert _offers_no_workspace(body), body
    assert body["ws_level"] is None


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_user_info_offers_no_workspace_to_a_sso_member_without_one(
    kind, organization, team, creator, identity_provider
):
    _default_workspace(organization, creator)
    caller = _caller(kind, organization, team)

    body = _user_info(_client(caller, identity_provider))

    assert _offers_no_workspace(body), body
    assert body["ws_level"] is None


def test_user_info_still_offers_an_admin_the_default_workspace(
    organization, team, creator, identity_provider
):
    default = _default_workspace(organization, creator)
    admin = _caller("admin_no_workspace", organization, team)

    body = _user_info(_client(admin, identity_provider))

    assert body["default_workspace_id"] == str(default.id), body


def test_user_info_still_offers_a_member_their_workspace(
    organization, team, creator, identity_provider
):
    _default_workspace(organization, creator)
    member = _caller("member_with_workspace", organization, team)

    body = _user_info(_client(member, identity_provider))

    assert body["default_workspace_id"] == str(team.id), body
    assert body["default_workspace_role"] is not None, body


def _project_link(rows, creator, access_type):
    return SharedLink.no_workspace_objects.create(
        resource_type=ResourceType.PROJECT,
        resource_id=str(rows["project"].id),
        access_type=access_type,
        created_by=creator,
        organization=rows["project"].organization,
        workspace=rows["project"].workspace,
    )


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_a_public_shared_link_opens_the_same_with_a_session_without_a_workspace(
    kind, organization, team, creator, identity_provider, rows
):
    link = _project_link(rows, creator, AccessType.PUBLIC)
    caller = _caller(kind, organization, team)
    path = f"/tracer/shared/{link.token}/"

    anonymous = APIClient().get(path)
    signed_in = _client(caller, identity_provider).get(path)

    assert anonymous.status_code == 200, anonymous.content
    assert signed_in.status_code == anonymous.status_code, signed_in.content
    assert signed_in.json() == anonymous.json()
    assert str(rows["project"].id) in signed_in.content.decode()


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_a_restricted_shared_link_still_checks_its_own_list(
    kind, organization, team, creator, identity_provider, rows
):
    link = _project_link(rows, creator, AccessType.RESTRICTED)
    caller = _caller(kind, organization, team)
    path = f"/tracer/shared/{link.token}/"

    # Not on the list: the link's own refusal, not the no-workspace one.
    refused = _client(caller, identity_provider).get(path)
    assert refused.status_code == 403, refused.content
    assert not _refused(refused), refused.content

    SharedLinkAccess.no_workspace_objects.create(
        shared_link=link, email=caller.email, granted_by=creator
    )
    granted = _client(caller, identity_provider).get(path)
    assert granted.status_code == 200, granted.content
    assert str(rows["project"].id) in granted.content.decode()


def _issue_link(rows, creator):
    """A public link to an Error Feed issue in the synthetic project's workspace."""
    return SharedLink.no_workspace_objects.create(
        resource_type=ResourceType.ERROR_FEED_ISSUE,
        resource_id=str(uuid.uuid4()),
        access_type=AccessType.PUBLIC,
        created_by=creator,
        organization=rows["project"].organization,
        workspace=rows["project"].workspace,
    )


def _built_in_link_scope(link, build, *args):
    return {"link": str(link.id), "built": build.__name__}


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_each_shared_link_route_answers_the_same_with_a_session(
    kind, organization, team, creator, identity_provider, rows, monkeypatch
):
    # The issue sidebar and trace are built from ClickHouse, which the tests do
    # not serve: only that build step returns a fixed payload. The link lookup,
    # its access rules and the no-workspace gate run as they are.
    monkeypatch.setattr(
        "tracer.views.shared_link._in_link_workspace", _built_in_link_scope
    )
    project_link = _project_link(rows, creator, AccessType.PUBLIC)
    issue_link = _issue_link(rows, creator)
    caller = _caller(kind, organization, team)
    # The three current shared-link routes (tracer/urls.py).
    paths = [
        f"/tracer/shared/{project_link.token}/",
        f"/tracer/shared/{issue_link.token}/sidebar/",
        f"/tracer/shared/{issue_link.token}/traces/{uuid.uuid4()}/",
    ]

    for path in paths:
        anonymous = APIClient().get(path)
        signed_in = _client(caller, identity_provider).get(path)

        assert anonymous.status_code == 200, (path, anonymous.content)
        assert signed_in.status_code == 200, (path, signed_in.content)
        assert signed_in.content == anonymous.content, path


def _scoped_request(organization, path, method="get"):
    request = Request(getattr(RequestFactory(), method)(path))
    request.auth_scope = SimpleNamespace(org_id=organization.id)
    return request


@pytest.mark.parametrize(
    "path",
    [
        # Made-up paths under the shared-link routes, and variants of the
        # real ones with a segment more, one less, or no trailing slash.
        "/tracer/shared/",
        "/tracer/shared/token",
        "/tracer/shared/token//",
        "/tracer/shared/token/extra/",
        "/tracer/shared/token/sidebar",
        "/tracer/shared/token/sidebar/extra/",
        "/tracer/shared/token/traces/",
        "/tracer/shared/token/traces/trace",
        "/tracer/shared/token/traces/trace/extra/",
        "/tracer/shared-links/",
        "/accounts/accept-invitation/uid/",
        "/accounts/accept-invitation/uid/token",
        "/accounts/accept-invitation/uid/token/extra/",
    ],
)
def test_other_paths_near_the_exact_routes_are_refused(organization, path):
    member = _org_only_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)

    with pytest.raises(PermissionDenied) as raised:
        APIKeyAuthentication()._set_workspace_context(
            _scoped_request(organization, path), member
        )

    assert raised.value.get_codes() == NO_WORKSPACE_CODE


@pytest.mark.parametrize(
    "path",
    [
        "/tracer/shared/token/",
        "/tracer/shared/token/sidebar/",
        "/tracer/shared/token/traces/trace/",
        "/accounts/accept-invitation/uid/token/",
    ],
)
def test_the_exact_routes_pass_the_gate_for_reads_only(organization, path):
    member = _org_only_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)

    for read in ("get", "head"):
        APIKeyAuthentication()._set_workspace_context(
            _scoped_request(organization, path, method=read), member
        )
        clear_workspace_context()
    # OPTIONS is neither a read nor a write: the no-workspace refusal answers.
    with pytest.raises(PermissionDenied) as refused:
        APIKeyAuthentication()._set_workspace_context(
            _scoped_request(organization, path, method="options"), member
        )
    assert refused.value.get_codes() == NO_WORKSPACE_CODE
    # A write to the same path is never exempt: the write check answers first.
    with pytest.raises(PermissionDenied) as raised:
        APIKeyAuthentication()._set_workspace_context(
            _scoped_request(organization, path, method="post"), member
        )
    assert raised.value.get_codes() != NO_WORKSPACE_CODE


def _invitation_path(user):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return f"/accounts/accept-invitation/{uid}/{token}/"


@pytest.mark.parametrize("kind", BELOW_ADMIN)
def test_the_invitation_check_answers_the_invitee_with_no_workspace(
    kind, organization, team, identity_provider
):
    caller = _caller(kind, organization, team)
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=caller.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[],
    )
    path = _invitation_path(caller)
    before = _user_row(caller)

    response = _client(caller, identity_provider).get(path)

    assert response.status_code == 200, response.content
    assert response.json() == {
        "valid": True,
        "email": caller.email,
        "org_name": organization.display_name or organization.name,
    }
    assert _user_row(caller) == before
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING

    password = "Synthetic-pass-456"
    accepted = _client(caller, identity_provider).post(
        path,
        {"new_password": password, "repeat_password": password},
        format="json",
    )

    # The POST still meets the existing write check, not the read exemption.
    assert accepted.status_code == 403, accepted.content
    assert not _refused(accepted), accepted.content
    assert _user_row(caller) == before
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING


def _plain_read(path="/tracer/trace/"):
    return Request(RequestFactory().get(path))


@pytest.mark.parametrize(
    "level, role",
    [
        (Level.MEMBER, OrganizationRoles.MEMBER),
        (Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY),
    ],
)
def test_a_failed_default_workspace_is_refused_below_admin(organization, level, role):
    user = _org_only_user(organization, level, role)

    with (
        patch(
            "accounts.authentication.get_or_create_default_workspace",
            side_effect=DatabaseError("synthetic"),
        ),
        patch("accounts.authentication.logger") as auth_logger,
        pytest.raises(PermissionDenied) as raised,
    ):
        APIKeyAuthentication()._set_workspace_context(_plain_read(), user)

    assert str(raised.value.detail) == NO_WORKSPACE_DENIED
    assert raised.value.get_codes() == NO_WORKSPACE_CODE
    auth_logger.error.assert_called_once_with(
        "default_workspace_create_failed", error_type="DatabaseError"
    )
    assert not WorkspaceMembership.no_workspace_objects.filter(user=user).exists()


def test_a_failed_default_workspace_leaves_an_admin_unchanged(organization):
    admin = _org_only_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
    request = _plain_read()

    with (
        patch(
            "accounts.authentication.get_or_create_default_workspace",
            side_effect=DatabaseError("synthetic"),
        ),
        patch("accounts.authentication.logger") as auth_logger,
    ):
        APIKeyAuthentication()._set_workspace_context(request, admin)

    assert request.workspace is None
    assert request.organization == organization
    assert request.organization_level == Level.ADMIN
    auth_logger.error.assert_called_once()
