"""Unit tests for the Linear issue description builder.

The view itself (POST /tracer/feed/issues/{cluster_id}/create-linear-issue/)
is exercised end-to-end elsewhere; this file pins the description shape so
Linear tickets keep landing with a backlink to the cluster and — when a
cluster RCA has run — its synthesis, fix, confidence, and (UUID-only)
evidence traces inline. When a trace is supplied, the evaluator's reasoning
for that sampled trace is appended best-effort.

The connection-scope tests at the end call both views directly with the scope
the authentication class resolves, and pin which Linear connection they use:
only one in the organization resolved for the request, never one in the
user's stored organization. A request with no workspace reads the
organization's connections only for an Admin or Owner, and an issue goes only
to the connection of the cluster's own workspace. The RCA comment posted on a
linked issue after an analysis follows the same workspace rule.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import redis.exceptions
from django.core.cache import cache
from django.db.models import Q
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from integrations.models.integration_connection import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_workspace,
    set_workspace_context,
)
from tfc.tests.sign_in import SignedInClient, password_sign_in
from tracer.models.observation_span import EvalTargetType
from tracer.models.project import Project
from tracer.models.trace_error_analysis import ClusterSource, TraceErrorGroup
from tracer.utils.feed import post_rca_comment_to_linked_issue
from tracer.views.feed.linear_issue_view import (
    CreateLinearIssueView,
    LinearTeamsView,
    _build_issue_description,
    _cluster_url,
    _linear_connection_for_request,
    _link_claim_key,
)

# ---------------------------------------------------------------------------
# _cluster_url helper
# ---------------------------------------------------------------------------


@override_settings(APP_BASE_URL="https://app.futureagi.com")
class TestClusterUrl(SimpleTestCase):
    def test_builds_url_from_app_url_and_scheme(self):
        url = _cluster_url("E-ABC123")
        assert url == "https://app.futureagi.com/dashboard/error-feed/E-ABC123"


@override_settings(APP_BASE_URL="http://localhost:3000")
class TestClusterUrlOnALoopbackInstall(SimpleTestCase):
    def test_keeps_http_for_localhost(self):
        assert _cluster_url("E-ABC123") == (
            "http://localhost:3000/dashboard/error-feed/E-ABC123"
        )


@override_settings(APP_BASE_URL="")
class TestClusterUrlWithoutAppUrl(SimpleTestCase):
    def test_returns_empty_when_app_url_unset(self):
        # No APP_URL configured (some envs); helper returns "" so the
        # description builder can fall back to a non-link mention.
        assert _cluster_url("E-ABC123") == ""


# ---------------------------------------------------------------------------
# _build_issue_description
# ---------------------------------------------------------------------------


def _cluster(
    cluster_id="E-CAFEBABE",
    priority="high",
    unique_traces=12,
    issue_group="timeout",
    rca_synthesis=None,
    rca_fix=None,
    rca_confidence=None,
    rca_evidence_trace_ids=None,
    project_id="11111111-1111-1111-1111-111111111111",
    source=ClusterSource.SCANNER,
    eval_config_id=None,
    eval_target_type=None,
):
    """Cluster fixture with every field _build_issue_description reads."""
    return SimpleNamespace(
        project_id=project_id,
        source=source,
        eval_config_id=eval_config_id,
        eval_target_type=eval_target_type,
        cluster_id=cluster_id,
        priority=priority,
        unique_traces=unique_traces,
        issue_group=issue_group,
        rca_synthesis=rca_synthesis,
        rca_fix=rca_fix,
        rca_confidence=rca_confidence,
        rca_evidence_trace_ids=rca_evidence_trace_ids,
    )


@override_settings(APP_BASE_URL="https://app.futureagi.com")
class TestBuildIssueDescriptionBacklink(SimpleTestCase):
    """The backlink must always be the first line — it's the only piece
    of context that lets a Linear assignee actually find the cluster."""

    def test_backlink_is_first_line(self):
        body = _build_issue_description(_cluster("E-1"), trace_id=None)
        first = body.splitlines()[0]
        assert "[View in Future AGI](" in first
        assert "/dashboard/error-feed/E-1" in first
        assert "`E-1`" in first

    def test_no_rca_sections_when_cluster_has_no_synthesis(self):
        body = _build_issue_description(_cluster("E-1"), trace_id=None)
        assert "## Root cause analysis" not in body
        assert "## Recommended fix" not in body
        assert "Confidence:" not in body
        assert "Evidence traces:" not in body


@override_settings(APP_BASE_URL="")
class TestBuildIssueDescriptionWithoutAppUrl(SimpleTestCase):
    def test_falls_back_to_plain_cluster_mention(self):
        body = _build_issue_description(_cluster("E-1"), trace_id=None)
        first = body.splitlines()[0]
        # No URL → no markdown link, but cluster_id still mentioned.
        assert "[View in Future AGI](" not in body
        assert "`E-1`" in first


@override_settings(APP_BASE_URL="https://app.futureagi.com")
class TestBuildIssueDescriptionRca(SimpleTestCase):
    def test_synthesis_fix_and_confidence_rendered(self):
        cluster = _cluster(
            "E-1",
            rca_synthesis="Upstream returns null on timeout, unchecked.",
            rca_fix="Guard response.data before use.",
            rca_confidence="high",
        )
        body = _build_issue_description(cluster, trace_id=None)

        assert "## Root cause analysis" in body
        assert "Upstream returns null on timeout, unchecked." in body
        assert "## Recommended fix" in body
        assert "Guard response.data before use." in body
        assert "Confidence: **high**" in body

    def test_fix_omitted_without_rca_fix(self):
        cluster = _cluster("E-1", rca_synthesis="Synthesis only.")
        body = _build_issue_description(cluster, trace_id=None)

        assert "## Root cause analysis" in body
        assert "## Recommended fix" not in body
        assert "Confidence:" not in body

    def test_evidence_uuid_filter_drops_aliases_and_caps_at_five(self):
        # Pre-alias-fix runs persisted LLM-facing labels (T01, Sp01) mixed
        # in with real trace UUIDs; only the UUIDs are meaningful outside
        # the run, and at most five should ship.
        real = [str(uuid.uuid4()) for _ in range(6)]
        cluster = _cluster(
            "E-1",
            rca_synthesis="Synthesis.",
            rca_evidence_trace_ids=[
                "T01",
                real[0],
                "Sp01",
                real[1],
                real[2],
                real[3],
                real[4],
                real[5],
            ],
        )
        body = _build_issue_description(cluster, trace_id=None)

        assert "Evidence traces:" in body
        # Aliases never appear.
        assert "T01" not in body
        assert "Sp01" not in body
        # Capped at five — the first five UUIDs ship, the sixth does not.
        for tid in real[:5]:
            assert tid in body
        assert real[5] not in body


@override_settings(APP_BASE_URL="https://app.futureagi.com")
class TestBuildIssueDescriptionTraceJudge(SimpleTestCase):
    @patch("tracer.views.feed.linear_issue_view.trace_judge")
    def test_evaluator_reasoning_rendered_with_score(self, mock_judge):
        mock_judge.return_value = ("Output drifted from the rubric.", 0.42)

        trace_id = uuid.uuid4()
        cluster = _cluster("E-1")
        body = _build_issue_description(cluster, trace_id=trace_id)

        # The judge reads only the issue's own project's eval rows.
        mock_judge.assert_called_once_with(
            str(trace_id), cluster.project_id, rows_q=None
        )
        assert "## Evaluator reasoning — sampled trace (0.42/1.00)" in body
        assert "Output drifted from the rubric." in body

    @patch("tracer.views.feed.linear_issue_view.trace_judge")
    def test_eval_issue_judge_scoped_to_the_issue_eval(self, mock_judge):
        mock_judge.return_value = ("Skipped verification.", 0.4)
        cfg_id = uuid.uuid4()
        trace_id = uuid.uuid4()
        cluster = _cluster(
            "E-1",
            source=ClusterSource.EVAL,
            eval_config_id=cfg_id,
            eval_target_type=EvalTargetType.TRACE,
        )

        _build_issue_description(cluster, trace_id=trace_id)

        mock_judge.assert_called_once_with(
            str(trace_id),
            cluster.project_id,
            rows_q=Q(target_type=EvalTargetType.TRACE)
            & Q(custom_eval_config_id=cfg_id),
        )

    @patch("tracer.views.feed.linear_issue_view.trace_judge")
    def test_no_score_suffix_when_score_is_none(self, mock_judge):
        mock_judge.return_value = ("Reasoning without a score.", None)

        body = _build_issue_description(_cluster("E-1"), trace_id=uuid.uuid4())

        assert "## Evaluator reasoning — sampled trace" in body
        assert "/1.00" not in body
        assert "Reasoning without a score." in body

    @patch("tracer.views.feed.linear_issue_view.trace_judge")
    def test_judge_raising_is_best_effort(self, mock_judge):
        # The lookup failing must not abort ticket creation: the
        # description is still built (backlink present), the evaluator
        # section is dropped, and the exception does not propagate.
        mock_judge.side_effect = RuntimeError("CH outage")

        body = _build_issue_description(_cluster("E-1"), trace_id=uuid.uuid4())

        assert "[View in Future AGI](" in body
        assert "## Evaluator reasoning" not in body

    @patch("tracer.views.feed.linear_issue_view.trace_judge")
    def test_no_judge_call_when_trace_id_is_none(self, mock_judge):
        body = _build_issue_description(_cluster("E-1"), trace_id=None)

        # No trace selected → skip the evaluator lookup entirely.
        mock_judge.assert_not_called()
        assert "[View in Future AGI](" in body
        assert "## Evaluator reasoning" not in body


# ---------------------------------------------------------------------------
# Connection scope: the request's organization, never the user's stored one
# ---------------------------------------------------------------------------

TOKEN_A = "linear-key-org-a"
TOKEN_B = "linear-key-org-b"


@pytest.fixture
def _error_feed_entitled(monkeypatch):
    # The license gate is covered elsewhere; open it so the view body runs.
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)


def _decrypt_stub(raw):
    """Stand-in for CredentialManager.decrypt: the stored bytes are the key."""
    return {"api_key": bytes(raw).decode()}


def _linear_http_response(*args, json=None, headers=None, **kwargs):
    """Fake Linear GraphQL reply; team ids and issue keys name the key used."""
    api_key = headers["Authorization"]
    response = MagicMock()
    response.raise_for_status.return_value = None
    if "issueCreate" in json["query"]:
        response.json.return_value = {
            "data": {
                "issueCreate": {
                    "success": True,
                    "issue": {
                        "id": f"issue-{api_key}",
                        "identifier": f"KEY-{api_key}",
                        "url": f"https://linear.app/example/issue/{api_key}",
                        "title": "Upstream timeout",
                    },
                }
            }
        }
    else:
        response.json.return_value = {
            "data": {
                "teams": {
                    "nodes": [{"id": f"team-{api_key}", "name": "Team", "key": "T"}]
                }
            }
        }
    return response


def _used_keys(http_post):
    return [
        call.kwargs["headers"]["Authorization"] for call in http_post.call_args_list
    ]


def _join_second_org(user):
    organization = Organization.objects.create(name="Second Organization")
    workspace = Workspace.objects.create(
        name="Second Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    return organization, workspace


def _sibling_workspace(organization, user):
    return Workspace.objects.create(
        name="Sibling Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _org_user_without_workspace(organization, role, level):
    """An active organization member with no workspace membership."""
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Organization Member",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    return member


def _linear_connection(organization, workspace, user, api_key):
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=IntegrationPlatform.LINEAR,
        display_name="Linear",
        host_url="https://linear.app",
        encrypted_credentials=api_key.encode(),
        external_project_name="linear",
        status=ConnectionStatus.ACTIVE,
        backfill_completed=True,
    )


def _feed_cluster(organization, workspace, cluster_id):
    project = Project.objects.create(
        name=f"Project {cluster_id}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    return TraceErrorGroup.objects.create(
        project=project,
        cluster_id=cluster_id,
        error_type="timeout",
        title="Upstream timeout",
    )


def _call_view(view, request, user, organization, workspace, **view_kwargs):
    """Run ``view`` with the scope authentication would have resolved.

    force_authenticate skips the authentication class, so the request's
    organization/workspace and the model-manager context are set here the
    way that class sets them.
    """
    force_authenticate(request, user=user)
    if organization is not None:
        request.organization = organization
    request.workspace = workspace
    clear_workspace_context()
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        with (
            patch(
                "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
                side_effect=_decrypt_stub,
            ),
            patch(
                "integrations.services.linear_service.requests.post",
                side_effect=_linear_http_response,
            ) as http_post,
        ):
            response = view.as_view()(request, **view_kwargs)
    finally:
        clear_workspace_context()
    return response, http_post


def _get_teams(user, organization, workspace):
    request = APIRequestFactory().get("/tracer/feed/integrations/linear/teams/")
    return _call_view(LinearTeamsView, request, user, organization, workspace)


def _create_issue(user, organization, workspace, cluster):
    request = APIRequestFactory().post(
        f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
        {"team_id": "team-local-test"},
        format="json",
    )
    return _call_view(
        CreateLinearIssueView,
        request,
        user,
        organization,
        workspace,
        cluster_id=cluster.cluster_id,
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
@pytest.mark.parametrize("workspace_resolved", [True, False])
def test_member_of_two_orgs_acting_in_second_org_uses_only_its_connection(
    user, organization, workspace, workspace_resolved
):
    org_b, workspace_b = _join_second_org(user)
    _linear_connection(organization, workspace, user, TOKEN_A)
    _linear_connection(org_b, workspace_b, user, TOKEN_B)
    cluster_b = _feed_cluster(org_b, workspace_b, "E-ORG-B")
    request_workspace = workspace_b if workspace_resolved else None

    response, http_post = _get_teams(user, org_b, request_workspace)

    assert response.status_code == 200
    assert response.data["result"]["connected"] is True
    assert [team["id"] for team in response.data["result"]["teams"]] == [
        f"team-{TOKEN_B}"
    ]
    assert _used_keys(http_post) == [TOKEN_B]

    response, http_post = _create_issue(user, org_b, request_workspace, cluster_b)

    assert response.status_code == 200
    assert response.data["result"]["issue_id"] == f"KEY-{TOKEN_B}"
    assert _used_keys(http_post) == [TOKEN_B]
    cluster_b.refresh_from_db()
    assert cluster_b.external_issue_id == f"KEY-{TOKEN_B}"


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
@pytest.mark.parametrize("workspace_resolved", [True, False])
def test_former_member_with_stale_profile_org_never_gets_old_org_connection(
    user, organization, workspace, workspace_resolved
):
    org_b, workspace_b = _join_second_org(user)
    _linear_connection(organization, workspace, user, TOKEN_A)
    cluster_b = _feed_cluster(org_b, workspace_b, "E-ORG-B")
    # Removed from org A, but the stored profile organization still names A.
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(is_active=False)
    user.refresh_from_db()
    assert user.organization_id == organization.id
    # The connection must come from the request's organization even when the
    # stored profile organization still names A.
    request_workspace = workspace_b if workspace_resolved else None

    response, http_post = _get_teams(user, org_b, request_workspace)

    assert response.status_code == 200
    assert response.data["result"] == {"connected": False, "teams": []}
    http_post.assert_not_called()

    response, http_post = _create_issue(user, org_b, request_workspace, cluster_b)

    assert response.status_code == 400
    http_post.assert_not_called()
    assert TOKEN_A not in _used_keys(http_post)
    cluster_b.refresh_from_db()
    assert not cluster_b.external_issue_url
    assert not cluster_b.external_issue_id


@pytest.mark.django_db
def test_lookup_without_request_org_does_not_fall_back_to_profile_org(
    user, organization, workspace
):
    # Routed requests to these views always carry a resolved organization
    # (authentication denies the request otherwise). The lookup itself must
    # still never fall back to the user's stored organization.
    _linear_connection(organization, workspace, user, TOKEN_A)
    request = SimpleNamespace(user=user, organization=None, workspace=None)

    assert _linear_connection_for_request(request) is None


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
@pytest.mark.parametrize(
    ("role", "level", "sees_teams"),
    [
        (OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER, False),
        (OrganizationRoles.MEMBER, Level.MEMBER, False),
        (OrganizationRoles.ADMIN, Level.ADMIN, True),
    ],
)
def test_no_workspace_teams_read_needs_org_admin(
    user, organization, role, level, sees_teams
):
    # Linear is connected only in a workspace the requesting user has no
    # membership of, and no workspace resolves for the request.
    sibling = _sibling_workspace(organization, user)
    _linear_connection(organization, sibling, user, TOKEN_B)
    requester = _org_user_without_workspace(organization, role, level)

    response, http_post = _get_teams(requester, organization, None)

    assert response.status_code == 200
    if sees_teams:
        assert response.data["result"]["connected"] is True
        assert _used_keys(http_post) == [TOKEN_B]
    else:
        assert response.data["result"] == {"connected": False, "teams": []}
        http_post.assert_not_called()


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
@pytest.mark.parametrize("workspace_resolved", [True, False])
@pytest.mark.parametrize("cluster_workspace_connected", [True, False])
def test_issue_goes_only_to_the_cluster_workspace_connection(
    user, organization, workspace, workspace_resolved, cluster_workspace_connected
):
    cluster = _feed_cluster(organization, workspace, "E-WS-A")
    if cluster_workspace_connected:
        _linear_connection(organization, workspace, user, TOKEN_A)
    # A sibling workspace of the same organization connects Linear last.
    sibling = _sibling_workspace(organization, user)
    _linear_connection(organization, sibling, user, TOKEN_B)
    request_workspace = workspace if workspace_resolved else None

    response, http_post = _create_issue(user, organization, request_workspace, cluster)

    assert TOKEN_B not in _used_keys(http_post)
    cluster.refresh_from_db()
    if cluster_workspace_connected:
        assert response.status_code == 200
        assert _used_keys(http_post) == [TOKEN_A]
        assert cluster.external_issue_id == f"KEY-{TOKEN_A}"
    else:
        assert response.status_code == 400
        http_post.assert_not_called()
        assert not cluster.external_issue_url
        assert not cluster.external_issue_id


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_issue_for_a_project_without_workspace_is_declined(
    user, organization, workspace
):
    _linear_connection(organization, workspace, user, TOKEN_A)
    cluster = _feed_cluster(organization, workspace, "E-NO-WS")
    Project.no_workspace_objects.filter(pk=cluster.project_id).update(workspace=None)

    response, http_post = _create_issue(user, organization, None, cluster)

    assert response.status_code == 400
    http_post.assert_not_called()
    cluster.refresh_from_db()
    assert not cluster.external_issue_url
    assert not cluster.external_issue_id


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_single_org_member_keeps_using_their_org_connection(
    user, organization, workspace
):
    _linear_connection(organization, workspace, user, TOKEN_A)
    cluster = _feed_cluster(organization, workspace, "E-ORG-A")

    response, http_post = _get_teams(user, organization, workspace)

    assert response.status_code == 200
    assert response.data["result"]["connected"] is True
    assert [team["id"] for team in response.data["result"]["teams"]] == [
        f"team-{TOKEN_A}"
    ]
    assert _used_keys(http_post) == [TOKEN_A]

    response, http_post = _create_issue(user, organization, workspace, cluster)

    assert response.status_code == 200
    assert response.data["result"]["issue_id"] == f"KEY-{TOKEN_A}"
    assert _used_keys(http_post) == [TOKEN_A]
    cluster.refresh_from_db()
    assert cluster.external_issue_id == f"KEY-{TOKEN_A}"


def _linked_cluster_with_rca(organization, workspace, cluster_id):
    cluster = _feed_cluster(organization, workspace, cluster_id)
    TraceErrorGroup.objects.filter(pk=cluster.pk).update(
        external_issue_id=f"KEY-{cluster_id}",
        external_issue_url=f"https://linear.app/example/issue/{cluster_id}",
        rca_synthesis="The upstream call times out under load.",
    )
    return cluster


def _post_rca_comment(cluster, bound_workspace, organization, user):
    """Post the RCA comment with ``bound_workspace`` as the thread's context."""
    clear_workspace_context()
    if bound_workspace is not None:
        set_workspace_context(
            workspace=bound_workspace, organization=organization, user=user
        )
    try:
        with (
            patch(
                "integrations.services.credentials.CredentialManager.decrypt",
                side_effect=_decrypt_stub,
            ),
            patch(
                "integrations.services.linear_service.LinearService.create_comment",
                return_value={"id": "comment-1", "url": None},
            ) as create_comment,
        ):
            posted = post_rca_comment_to_linked_issue(str(cluster.pk))
        context_after = get_current_workspace()
    finally:
        clear_workspace_context()
    return posted, create_comment, context_after


@pytest.mark.django_db
@pytest.mark.parametrize("bound", ["none", "sibling"])
@pytest.mark.parametrize("cluster_workspace_connected", [True, False])
def test_rca_comment_goes_only_to_the_cluster_workspace_connection(
    user, organization, workspace, bound, cluster_workspace_connected
):
    cluster = _linked_cluster_with_rca(organization, workspace, "E-RCA-A")
    if cluster_workspace_connected:
        _linear_connection(organization, workspace, user, TOKEN_A)
    # A sibling workspace of the same organization connects Linear last.
    sibling = _sibling_workspace(organization, user)
    _linear_connection(organization, sibling, user, TOKEN_B)
    bound_workspace = sibling if bound == "sibling" else None

    posted, create_comment, context_after = _post_rca_comment(
        cluster, bound_workspace, organization, user
    )

    used_keys = [call.args[0]["api_key"] for call in create_comment.call_args_list]
    assert TOKEN_B not in used_keys
    # The thread's own context is back once the lookup is done.
    assert context_after == bound_workspace
    if cluster_workspace_connected:
        assert posted is True
        assert used_keys == [TOKEN_A]
        assert create_comment.call_args.args[1] == "KEY-E-RCA-A"
    else:
        assert posted is False
        create_comment.assert_not_called()


@pytest.mark.django_db
def test_rca_comment_for_a_project_without_workspace_is_not_posted(
    user, organization, workspace
):
    _linear_connection(organization, workspace, user, TOKEN_A)
    cluster = _linked_cluster_with_rca(organization, workspace, "E-RCA-NO-WS")
    Project.no_workspace_objects.filter(pk=cluster.project_id).update(workspace=None)

    posted, create_comment, _ = _post_rca_comment(cluster, None, organization, user)

    assert posted is False
    create_comment.assert_not_called()


def _support_session(user, organization, workspace):
    """A client carrying a session support started for ``user``."""
    from accounts.services.sos_service import start_sos_session

    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _linear_calls():
    return (
        patch(
            "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
            side_effect=_decrypt_stub,
        ),
        patch(
            "integrations.services.linear_service.requests.post",
            side_effect=_linear_http_response,
        ),
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_a_support_session_cannot_list_linear_teams(user, organization, workspace):
    _linear_connection(organization, workspace, user, TOKEN_A)
    url = "/tracer/feed/integrations/linear/teams/"
    support = _support_session(user, organization, workspace)
    own_sign_in = password_sign_in(user, workspace)
    decrypt, post = _linear_calls()

    with decrypt, post as http_post:
        refused = support.get(url)

        assert refused.status_code == 403, refused.content
        assert refused.json()["code"] == "support_session"
        http_post.assert_not_called()

        own = own_sign_in.get(url)

    assert own.status_code == 200, own.content
    assert _used_keys(http_post) == [TOKEN_A]


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_a_support_session_cannot_create_a_linear_issue(user, organization, workspace):
    _linear_connection(organization, workspace, user, TOKEN_A)
    cluster = _feed_cluster(organization, workspace, "E-SUPPORT")
    url = f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/"
    body = {"team_id": "team-local-test"}
    support = _support_session(user, organization, workspace)
    own_sign_in = password_sign_in(user, workspace)
    decrypt, post = _linear_calls()

    with decrypt, post as http_post:
        refused = support.post(url, body, format="json")

        assert refused.status_code == 403, refused.content
        assert refused.json()["code"] == "support_session"
        http_post.assert_not_called()
        cluster.refresh_from_db()
        assert not cluster.external_issue_id

        own = own_sign_in.post(url, body, format="json")

    assert own.status_code == 200, own.content
    assert _used_keys(http_post) == [TOKEN_A]
    cluster.refresh_from_db()
    assert cluster.external_issue_id == f"KEY-{TOKEN_A}"


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_no_workspace_admin_teams_list_matches_cluster_issue_creation(
    user, organization, workspace
):
    # Default workspace connects first (TOKEN_A); sibling connects later (TOKEN_B).
    _linear_connection(organization, workspace, user, TOKEN_A)
    sibling = _sibling_workspace(organization, user)
    _linear_connection(organization, sibling, user, TOKEN_B)
    cluster_default = _feed_cluster(organization, workspace, "E-ALIGN-A")
    cluster_sibling = _feed_cluster(organization, sibling, "E-ALIGN-B")

    # Without cluster_id or resolved workspace, teams list prefers the default workspace
    # connection so it matches issue creation for default-workspace clusters.
    teams_resp, teams_post = _get_teams(user, organization, None)
    assert teams_resp.status_code == 200
    assert teams_resp.data["result"]["connected"] is True
    assert _used_keys(teams_post) == [TOKEN_A]
    team_id_default = teams_resp.data["result"]["teams"][0]["id"]
    assert team_id_default == f"team-{TOKEN_A}"

    create_req = APIRequestFactory().post(
        f"/tracer/feed/issues/{cluster_default.cluster_id}/create-linear-issue/",
        {"team_id": team_id_default},
        format="json",
    )
    create_resp, create_post = _call_view(
        CreateLinearIssueView,
        create_req,
        user,
        organization,
        None,
        cluster_id=cluster_default.cluster_id,
    )
    assert create_resp.status_code == 200
    assert _used_keys(create_post) == [TOKEN_A]

    # With cluster_id, teams list resolves the cluster's own workspace connection.
    req = APIRequestFactory().get(
        "/tracer/feed/integrations/linear/teams/",
        {"cluster_id": cluster_sibling.cluster_id},
    )
    sib_teams_resp, sib_teams_post = _call_view(
        LinearTeamsView, req, user, organization, None
    )
    assert sib_teams_resp.status_code == 200
    assert _used_keys(sib_teams_post) == [TOKEN_B]
    team_id_sibling = sib_teams_resp.data["result"]["teams"][0]["id"]
    assert team_id_sibling == f"team-{TOKEN_B}"

    sib_create_req = APIRequestFactory().post(
        f"/tracer/feed/issues/{cluster_sibling.cluster_id}/create-linear-issue/",
        {"team_id": team_id_sibling},
        format="json",
    )
    sib_create_resp, sib_create_post = _call_view(
        CreateLinearIssueView,
        sib_create_req,
        user,
        organization,
        None,
        cluster_id=cluster_sibling.cluster_id,
    )
    assert sib_create_resp.status_code == 200
    assert _used_keys(sib_create_post) == [TOKEN_B]


@pytest.mark.django_db
def test_rca_comment_returns_false_on_lookup_db_error_and_restores_context(
    user, organization, workspace
):
    from django.db import DatabaseError

    cluster = _linked_cluster_with_rca(organization, workspace, "E-RCA-DB-ERR")
    sibling = _sibling_workspace(organization, user)

    with patch.object(
        TraceErrorGroup.objects, "filter", side_effect=DatabaseError("db down")
    ):
        assert post_rca_comment_to_linked_issue(str(cluster.pk)) is False

    clear_workspace_context()
    set_workspace_context(workspace=sibling, organization=organization, user=user)
    try:
        with patch(
            "tracer.views.feed.linear_issue_view._linear_connection_in_scope",
            side_effect=DatabaseError("lookup failed"),
        ):
            assert post_rca_comment_to_linked_issue(str(cluster.pk)) is False
        assert get_current_workspace() == sibling
    finally:
        clear_workspace_context()


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_concurrent_create_while_claim_held_returns_409_without_calling_linear(
    user, organization, workspace
):
    _linear_connection(organization, workspace, user, "lin-claim-held")
    cluster = _feed_cluster(organization, workspace, "E-CLAIM-HELD")
    claim_key = _link_claim_key(cluster.pk)
    cache.set(claim_key, "other-caller-token", timeout=45)
    try:
        resp, http_post = _create_issue(user, organization, workspace, cluster)
        assert resp.status_code == 409
        assert http_post.call_count == 0
    finally:
        cache.delete(claim_key)


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_link_written_during_linear_call_is_kept_and_reported_as_already_linked(
    user, organization, workspace
):
    _linear_connection(organization, workspace, user, "lin-race-winner")
    cluster = _feed_cluster(organization, workspace, "E-RACE-WINNER")
    claim_key = _link_claim_key(cluster.pk)
    winner_url = "https://linear.app/test/issue/ENG-1"
    winner_id = "ENG-1"

    def _simulate_concurrent_link(*args, **kwargs):
        TraceErrorGroup.objects.filter(pk=cluster.pk).update(
            external_issue_url=winner_url,
            external_issue_id=winner_id,
        )
        return _linear_http_response(*args, **kwargs)

    try:
        with (
            patch("tracer.views.feed.linear_issue_view.logger.error") as mock_log_error,
            patch(
                "integrations.services.linear_service.requests.post",
                side_effect=_simulate_concurrent_link,
            ),
        ):
            request = APIRequestFactory().post(
                f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
                {"team_id": "team-local-test"},
                format="json",
            )
            force_authenticate(request, user=user)
            request.organization = organization
            request.workspace = workspace
            clear_workspace_context()
            set_workspace_context(
                workspace=workspace, organization=organization, user=user
            )
            try:
                with patch(
                    "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
                    side_effect=_decrypt_stub,
                ):
                    resp = CreateLinearIssueView.as_view()(
                        request, cluster_id=cluster.cluster_id
                    )
            finally:
                clear_workspace_context()

        assert resp.status_code == 200
        assert resp.data["result"]["already_linked"] is True
        assert resp.data["result"]["issue_url"] == winner_url
        assert resp.data["result"]["issue_id"] == winner_id
        cluster.refresh_from_db()
        assert cluster.external_issue_url == winner_url
        assert cluster.external_issue_id == winner_id
        assert mock_log_error.called
        assert mock_log_error.call_args.args[0] == "linear_issue_link_conflict"
        assert "orphan_issue_id" in mock_log_error.call_args.kwargs
        assert "orphan_issue_url" in mock_log_error.call_args.kwargs
    finally:
        cache.delete(claim_key)


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_claim_held_during_linear_call_and_released_after_failure(
    user, organization, workspace
):
    _linear_connection(organization, workspace, user, "lin-claim-fail")
    cluster = _feed_cluster(organization, workspace, "E-CLAIM-FAIL")
    claim_key = _link_claim_key(cluster.pk)
    observed = []

    def _fail_in_linear(*args, **kwargs):
        observed.append(cache.get(claim_key))
        raise RuntimeError("linear down")

    try:
        request = APIRequestFactory().post(
            f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
            {"team_id": "team-local-test"},
            format="json",
        )
        force_authenticate(request, user=user)
        request.organization = organization
        request.workspace = workspace
        clear_workspace_context()
        set_workspace_context(workspace=workspace, organization=organization, user=user)
        try:
            with (
                patch(
                    "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
                    side_effect=_decrypt_stub,
                ),
                patch(
                    "integrations.services.linear_service.requests.post",
                    side_effect=_fail_in_linear,
                ),
            ):
                resp = CreateLinearIssueView.as_view()(
                    request, cluster_id=cluster.cluster_id
                )
        finally:
            clear_workspace_context()

        assert resp.status_code == 400
        assert len(observed) == 1
        assert observed[0] is not None
        assert cache.get(claim_key) is None
    finally:
        cache.delete(claim_key)


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_release_keeps_a_claim_taken_by_another_caller(user, organization, workspace):
    _linear_connection(organization, workspace, user, "lin-claim-steal")
    cluster = _feed_cluster(organization, workspace, "E-CLAIM-STEAL")
    claim_key = _link_claim_key(cluster.pk)

    def _replace_claim(*args, **kwargs):
        cache.set(claim_key, "second-caller-token", timeout=45)
        return _linear_http_response(*args, **kwargs)

    try:
        request = APIRequestFactory().post(
            f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
            {"team_id": "team-local-test"},
            format="json",
        )
        force_authenticate(request, user=user)
        request.organization = organization
        request.workspace = workspace
        clear_workspace_context()
        set_workspace_context(workspace=workspace, organization=organization, user=user)
        try:
            with (
                patch(
                    "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
                    side_effect=_decrypt_stub,
                ),
                patch(
                    "integrations.services.linear_service.requests.post",
                    side_effect=_replace_claim,
                ),
            ):
                resp = CreateLinearIssueView.as_view()(
                    request, cluster_id=cluster.cluster_id
                )
        finally:
            clear_workspace_context()

        assert resp.status_code == 200
        assert cache.get(claim_key) == "second-caller-token"
    finally:
        cache.delete(claim_key)


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
@pytest.mark.parametrize(
    "exc_cls",
    [redis.exceptions.ConnectionError, redis.exceptions.TimeoutError],
)
def test_claim_cache_unavailable_returns_503_without_calling_linear(
    user, organization, workspace, exc_cls
):
    _linear_connection(organization, workspace, user, "lin-cache-err")
    cluster = _feed_cluster(organization, workspace, "E-CACHE-ERR")
    claim_key = _link_claim_key(cluster.pk)
    try:
        with patch(
            "tracer.views.feed.linear_issue_view.cache.add",
            side_effect=exc_cls("redis down"),
        ):
            resp, http_post = _create_issue(user, organization, workspace, cluster)
        assert resp.status_code == 503
        assert http_post.call_count == 0
    finally:
        cache.delete(claim_key)


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_release_cache_error_keeps_success_response(user, organization, workspace):
    _linear_connection(organization, workspace, user, "lin-rel-err")
    cluster = _feed_cluster(organization, workspace, "E-REL-ERR")
    claim_key = _link_claim_key(cluster.pk)
    try:
        with patch(
            "tracer.views.feed.linear_issue_view.cache.get",
            side_effect=redis.exceptions.ConnectionError("redis down"),
        ):
            resp, _ = _create_issue(user, organization, workspace, cluster)
        assert resp.status_code == 200
        cluster.refresh_from_db()
        assert cluster.external_issue_url
    finally:
        cache.delete(claim_key)


@pytest.mark.django_db
@pytest.mark.usefixtures("_error_feed_entitled")
def test_already_linked_after_claim_returns_existing_link(
    user, organization, workspace
):
    _linear_connection(organization, workspace, user, "lin-post-claim")
    cluster = _feed_cluster(organization, workspace, "E-POST-CLAIM")
    claim_key = _link_claim_key(cluster.pk)
    existing_url = "https://linear.app/test/issue/ENG-99"
    existing_id = "ENG-99"
    real_add = cache.add

    def _link_then_claim(key, value, timeout=None):
        TraceErrorGroup.objects.filter(pk=cluster.pk).update(
            external_issue_url=existing_url,
            external_issue_id=existing_id,
        )
        return real_add(key, value, timeout=timeout)

    try:
        with patch(
            "tracer.views.feed.linear_issue_view.cache.add",
            side_effect=_link_then_claim,
        ):
            resp, http_post = _create_issue(user, organization, workspace, cluster)
        assert resp.status_code == 200
        assert resp.data["result"]["already_linked"] is True
        assert resp.data["result"]["issue_url"] == existing_url
        assert resp.data["result"]["issue_id"] == existing_id
        assert http_post.call_count == 0
    finally:
        cache.delete(claim_key)
