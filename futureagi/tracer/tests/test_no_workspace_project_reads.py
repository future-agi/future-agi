"""Project reads after authentication resolves an organization but no workspace."""

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.http import Http404
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User, Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from ai_tools.base import ToolContext
from ai_tools.tools.tracing.read_trace_span import ReadTraceSpanTool
from simulate.models import HostedHarnessJob
from simulate.tests.test_agent_overview_api import _agent, _environment
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import restored_workspace_context
from tracer.models.project import Project
from tracer.models.saved_view import SavedView
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.services.clickhouse.attribute_reads import (
    AttributeReadMetadata,
    AttributeValueRead,
    AttributeValueRow,
)
from tracer.tests._falcon_analysis import install_reader
from tracer.utils.workspace_scope import project_queryset_for_request

pytestmark = pytest.mark.django_db


@dataclass
class Caller:
    user: User
    organization: Organization
    org_api_key: OrgApiKey | None
    sees_projects: bool

    def get(self, path, *, workspace=None, **query):
        return self.dispatch(APIRequestFactory().get(path, query), workspace)

    def dispatch(self, request, workspace=None):
        request.organization = self.organization
        request.workspace = workspace
        request.org_api_key = self.org_api_key
        force_authenticate(request, user=self.user)
        route = resolve(request.path_info)
        with restored_workspace_context(
            workspace=workspace, organization=self.organization, user=self.user
        ):
            return route.func(request, *route.args, **route.kwargs)


ROLE_CASES = [
    pytest.param((Level.ADMIN, False, True), id="admin"),
    pytest.param((Level.OWNER, False, True), id="owner"),
    pytest.param((Level.MEMBER, False, False), id="member"),
    pytest.param((Level.VIEWER, False, False), id="viewer"),
]


@pytest.fixture(
    params=[*ROLE_CASES, pytest.param((Level.OWNER, True, False), id="bound-owner-key")]
)
def caller(request, user, organization, workspace):
    level, bound, sees_projects = request.param
    updated = OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(level=level, role=Level.to_org_string(level))
    assert updated == 1
    assert getattr(user, "workspace", None) is None
    key = None
    if bound:
        key = OrgApiKey(
            user=user, organization=organization, workspace=workspace, type="user"
        )
    return Caller(user, organization, key, sees_projects)


def test_why_events_read_the_authorized_project(caller, project, monkeypatch):
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", Mock())
    collect = Mock(return_value={"sources": [], "events": []})
    monkeypatch.setattr("tracer.views.why.events.collect", collect)
    response = caller.get(
        "/tracer/why/events/",
        project_id=project.pk,
        start="2024-01-01T00:00:00Z",
        end="2024-01-02T00:00:00Z",
    )
    assert response.status_code == (200 if caller.sees_projects else 404)
    if caller.sees_projects:
        assert collect.call_args.args[0] == project
    else:
        collect.assert_not_called()


def test_span_values_read_the_authorized_project(caller, project, monkeypatch):
    now = timezone.now()
    selector = Mock(query_window_end=now)
    selector.read_values.return_value = AttributeValueRead(
        (AttributeValueRow("value", "string", 1),),
        AttributeReadMetadata(True, "complete", None, now - timedelta(days=1), now, 1),
    )
    monkeypatch.setattr(
        "tracer.views.span_attributes.AttributeReadSelector",
        Mock(return_value=selector),
    )
    response = caller.get(
        "/api/traces/span-attribute-values/", project_id=project.pk, key="topic"
    )
    assert response.status_code == (200 if caller.sees_projects else 404)
    if caller.sees_projects:
        assert response.data["result"][0]["value"] == "value"
        assert selector.read_values.call_args.args[0] == [str(project.pk)]
    else:
        selector.read_values.assert_not_called()


def test_replay_eval_configs_belong_to_a_readable_project(caller, custom_eval_config):
    response = caller.get(
        "/tracer/replay-session/eval-configs/", project_id=custom_eval_config.project_id
    )
    assert response.status_code == (200 if caller.sees_projects else 404)
    if caller.sees_projects:
        configs = response.data["result"]["eval_configs"]
        assert [item["id"] for item in configs] == [str(custom_eval_config.pk)]


def test_imagine_poll_requires_a_readable_trace(caller, trace, workspace):
    view = SavedView.objects.create(
        project=trace.project,
        workspace=workspace,
        created_by=caller.user,
        name="Project analysis",
        tab_type="imagine",
        visibility="project",
    )
    response = caller.get(
        "/tracer/imagine-analysis/", saved_view_id=view.pk, trace_id=trace.pk
    )
    assert response.status_code == (200 if caller.sees_projects else 404)
    if caller.sees_projects:
        assert response.data["result"] == {"analyses": []}


def test_metric_recipes_require_a_resolved_workspace(caller, project, monkeypatch):
    monkeypatch.setattr(
        "tracer.views.derived_metric.metrics_enabled", Mock(return_value=True)
    )
    # Recipes require workspace membership before the view looks up a project.
    schema = Mock()
    monkeypatch.setattr("tracer.views.derived_metric._require_metric_schema", schema)
    path = "/tracer/derived-metrics/"
    assert caller.get(path, project_id=project.pk).status_code == 403
    schema.assert_not_called()
    resolved = caller.get(path, workspace=project.workspace, project_id=project.pk)
    assert resolved.status_code == 200
    schema.assert_called_once_with()


def test_metric_list_looks_up_the_project_in_the_callers_scope(caller, project):
    from tracer.views.derived_metric import DerivedMetricViewSet

    # Exercise the action's project lookup independently of workspace admission.
    request = SimpleNamespace(
        user=caller.user,
        organization=caller.organization,
        workspace=None,
        org_api_key=caller.org_api_key,
        validated_query_data={"project_id": project.pk, "limit": 1},
    )
    view = DerivedMetricViewSet(request=request)
    list_recipes = unwrap(DerivedMetricViewSet.list)
    with restored_workspace_context(
        workspace=None, organization=caller.organization, user=caller.user
    ):
        if caller.sees_projects:
            response = list_recipes(view, request)
            assert response.status_code == 200
            assert response.data["results"] == []
        else:
            with pytest.raises(Http404):
                list_recipes(view, request)


@pytest.fixture
def observe_worker(monkeypatch, settings):
    from tracer.tasks import exact_aggregation

    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    settings.EXACT_AGGREGATION_TASK_QUEUE = "exact_aggregation"
    enqueue = Mock()
    monkeypatch.setattr(
        exact_aggregation.refresh_exact_aggregation_snapshot, "apply_async", enqueue
    )
    analytics = object()
    monkeypatch.setattr(
        exact_aggregation, "_exact_observe_analytics", lambda: nullcontext(analytics)
    )
    return enqueue, analytics


@pytest.fixture
def graph_refresh(observe_project, monkeypatch, observe_worker):
    from tracer.tasks import exact_aggregation

    enqueue, analytics = observe_worker
    read = Mock(return_value={"nodes": [], "edges": []})
    monkeypatch.setattr(
        "tracer.services.clickhouse.exact_graph_reads.read_exact_agent_graph", read
    )

    def schedule(caller):
        response = caller.get(
            "/tracer/trace/agent_graph/", project_id=observe_project.pk, refresh=True
        )
        if not caller.sees_projects:
            assert response.status_code == 400
            enqueue.assert_not_called()
            return None
        assert response.status_code == 200
        enqueue.assert_called_once()
        job = enqueue.call_args.kwargs["kwargs"]
        identity = job["identity"]
        assert "workspace_id" not in identity
        assert identity["user_id"] == str(caller.user.pk)
        if caller.org_api_key is not None:
            assert identity["org_api_key_id"] == str(caller.org_api_key.pk)

        def run():
            with restored_workspace_context(
                workspace=None, organization=None, user=None
            ):
                return exact_aggregation._observe_payload(job["namespace"], identity)

        assert run() == read.return_value
        read.assert_called_once_with(
            analytics=analytics,
            project_id=str(observe_project.pk),
            filters=identity["filters"],
        )
        read.reset_mock()
        return run

    return schedule, read


def test_agent_graph_refresh_rechecks_organization_access(caller, graph_refresh):
    schedule, read = graph_refresh
    run = schedule(caller)
    if run is not None:
        OrganizationMembership.no_workspace_objects.filter(
            user=caller.user, organization=caller.organization
        ).update(level=Level.MEMBER, role=Level.to_org_string(Level.MEMBER))
        with pytest.raises(ValueError, match="project scope is unavailable"):
            run()
    read.assert_not_called()


def test_agent_graph_refresh_requires_the_scheduled_project(
    user, organization, observe_project, graph_refresh
):
    schedule, read = graph_refresh
    run = schedule(Caller(user, organization, None, True))
    Project.no_workspace_objects.filter(pk=observe_project.pk).update(deleted=True)
    with pytest.raises(ValueError, match="project scope is unavailable"):
        run()
    read.assert_not_called()


@pytest.fixture
def unbound_key(user, organization):
    key = OrgApiKey.no_workspace_objects.create(
        user=user, organization=organization, type="user"
    )
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    key.refresh_from_db()
    return key


def test_agent_graph_refresh_rechecks_key_binding(
    user, workspace, graph_refresh, unbound_key
):
    schedule, read = graph_refresh
    run = schedule(Caller(user, workspace.organization, unbound_key, True))
    OrgApiKey.no_workspace_objects.filter(pk=unbound_key.pk).update(workspace=workspace)
    with pytest.raises(ValueError, match="project scope is unavailable"):
        run()
    read.assert_not_called()


def _system_graph_request(
    project, *, path="/tracer/trace/get_graph_methods/", metric="latency", refresh=False
):
    if refresh:
        path += "?refresh=true"
    return APIRequestFactory().post(
        path,
        {
            "project_id": str(project.pk),
            "interval": "day",
            "req_data_config": {"id": metric, "type": "SYSTEM_METRIC"},
            "filters": [],
        },
        format="json",
    )


@pytest.mark.parametrize("caller", [(Level.OWNER, True, False)], indirect=True)
@pytest.mark.parametrize(
    ("path", "metric", "dispatcher", "detail"),
    [
        pytest.param(
            "/tracer/trace/get_graph_methods/",
            "latency",
            "tracer.views.trace.fetch_system_metric_graph_ch",
            "Project id is required and project should be of type observe",
            id="trace",
        ),
        pytest.param(
            "/tracer/observation-span/get_graph_methods/",
            "latency",
            "tracer.views.observation_span.fetch_system_metric_graph_ch",
            "Project not found or access denied",
            id="span",
        ),
        pytest.param(
            "/tracer/trace-session/get_session_graph_data/",
            "session_count",
            "tracer.views.trace_session.fetch_session_graph_ch",
            "Project not found",
            id="session",
        ),
        pytest.param(
            "/tracer/project/get_users_aggregate_graph_data/",
            "active_users",
            "tracer.views.project.fetch_user_system_metric_graph_ch",
            "Project not found.",
            id="users",
        ),
    ],
)
def test_system_graph_requires_a_workspace_for_bound_owner_key(
    caller, observe_project, monkeypatch, path, metric, dispatcher, detail
):
    dispatch = Mock()
    monkeypatch.setattr(dispatcher, dispatch)
    request = _system_graph_request(observe_project, path=path, metric=metric)
    response = caller.dispatch(request)
    assert response.status_code == 400
    assert response.data["detail"] == detail
    dispatch.assert_not_called()


@pytest.mark.parametrize(
    ("caller", "identity_source"),
    [
        pytest.param((Level.ADMIN, False, True), "session", id="admin-session"),
        pytest.param((Level.OWNER, False, True), "key", id="owner-unbound-key"),
        pytest.param(
            (Level.MEMBER, False, False), "workspace", id="member-user-workspace"
        ),
    ],
    indirect=["caller"],
)
def test_system_graph_refresh_reauthorizes_the_http_caller(
    caller, observe_project, observe_worker, unbound_key, identity_source, monkeypatch
):
    from tracer.services.clickhouse import graph_dispatch
    from tracer.tasks import exact_aggregation

    enqueue, analytics = observe_worker
    read = Mock(return_value={"metric_name": "latency", "data": []})
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", Mock())
    monkeypatch.setattr(
        graph_dispatch, "fetch_background_raw_system_metric_graph", read
    )
    if identity_source == "workspace":
        caller.user.workspace = observe_project.workspace
    elif identity_source == "key":
        caller.org_api_key = unbound_key
    request = _system_graph_request(observe_project, refresh=True)
    assert caller.dispatch(request).status_code == 200
    enqueue.assert_called_once()
    job = enqueue.call_args.kwargs["kwargs"]
    assert job["namespace"] == "observe-system-graph"
    identity = job["identity"]
    if identity_source == "workspace":
        assert identity["workspace_id"] == str(observe_project.workspace_id)
    else:
        assert "workspace_id" not in identity
        assert identity["user_id"] == str(caller.user.pk)
    if identity_source == "key":
        assert identity["org_api_key_id"] == str(unbound_key.pk)
    else:
        assert "org_api_key_id" not in identity
    with restored_workspace_context(workspace=None, organization=None, user=None):
        assert exact_aggregation._observe_payload(job["namespace"], identity) == (
            read.return_value
        )
    read.assert_called_once_with(
        analytics=analytics,
        project_id=str(observe_project.pk),
        filters=identity["filters"],
        interval="day",
        metric_id="latency",
        observe_type="trace",
    )


def test_dashboard_annotators_follow_project_access(caller, project, monkeypatch):
    from tracer.views.dashboard import AnnotationLabelScoresProjectPG

    read = Mock(return_value=[caller.user.pk])
    monkeypatch.setattr(
        AnnotationLabelScoresProjectPG, "annotator_ids_for_projects", read
    )
    response = caller.get(
        "/tracer/dashboard/filter_values/",
        source="traces",
        metric_type="annotation_metric",
        metric_name="annotator",
        project_ids=str(project.pk),
    )
    assert response.status_code == 200
    assert [v["value"] for v in response.data["result"]["values"]] == (
        [str(caller.user.pk)] if caller.sees_projects else []
    )
    if caller.sees_projects:
        read.assert_called_once_with([str(project.pk)])
    else:
        read.assert_not_called()


def test_issue_status_follows_project_access(caller, project, monkeypatch):
    monkeypatch.setattr("simulate.views.agent_fix_issue.check_ee_feature", Mock())
    issue = TraceErrorGroup.objects.create(
        project=project, cluster_id="support", error_type="investigation_finding"
    )
    jobs = Mock(return_value={})
    monkeypatch.setattr("simulate.views.agent_fix_issue.jobs_of_issues", jobs)
    response = caller.get(
        "/simulate/api/agent-fix-issues/", cluster_ids=issue.cluster_id
    )
    assert response.status_code == 200
    assert jobs.call_args.args[0] == ([issue] if caller.sees_projects else [])


def test_harness_evidence_requires_a_readable_linked_project(
    caller, observe_project, workspace, monkeypatch
):
    project = observe_project
    agent = _agent(caller.organization, workspace, "Support")
    agent.production_project = project
    agent.save(update_fields=["production_project"])
    environment = _environment(agent, 0)
    HostedHarnessJob.no_workspace_objects.filter(pk=environment.pk).update(
        workspace=None
    )
    peek = Mock(
        return_value={
            "turns": [],
            "turns_more": 0,
            "tool_calls": [],
            "starting_state": "not_recorded",
            "outcome": "passed",
        }
    )
    monkeypatch.setattr("simulate.views.harness_environment.peek", peek)
    response = caller.get(
        f"/simulate/api/harness-environments/{environment.pk}/evidence-sources/peek/",
        project_id=project.pk,
        kind="session",
        id="session-1",
    )
    assert response.status_code == (200 if caller.sees_projects else 404)
    if caller.sees_projects:
        peek.assert_called_once_with(project, "session", "session-1")
    else:
        peek.assert_not_called()


@pytest.mark.parametrize("caller", ROLE_CASES, indirect=True)
def test_trace_tool_uses_its_resolved_context(caller, trace, monkeypatch):
    caller.user.workspace = trace.project.workspace
    context = ToolContext(caller.user, caller.organization, workspace=None)
    reader = install_reader(monkeypatch, trace.project, str(trace.pk))
    tool = ReadTraceSpanTool()
    result = tool.run({"trace_id": str(trace.pk), "span_id": "shared-span"}, context)
    if caller.sees_projects:
        assert not result.is_error
        reader.list_by_trace.assert_called_once_with(
            str(trace.pk), project_id=str(trace.project_id)
        )
    else:
        assert result.error_code == "NOT_FOUND"
        reader.list_by_trace.assert_not_called()


def test_trace_tool_distinguishes_an_owner_session_from_its_bound_key(
    user, workspace, trace, monkeypatch
):
    from rest_framework.request import Request

    from accounts.authentication import APIKeyAuthentication

    key = OrgApiKey.no_workspace_objects.create(
        user=user, organization=workspace.organization, workspace=workspace, type="user"
    )
    request = Request(
        APIRequestFactory().get(
            "/ai-tools/tools/",
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
        )
    )
    principal, _ = APIKeyAuthentication().authenticate(request)
    assert principal == user
    assert request.org_api_key.workspace_id == workspace.pk

    reader = install_reader(monkeypatch, trace.project, str(trace.pk))
    tool = ReadTraceSpanTool()
    args = {"trace_id": str(trace.pk), "span_id": "shared-span"}
    session = ToolContext(principal, request.organization, workspace=None)
    bound = ToolContext(
        principal, request.organization, workspace=None, org_api_key=request.org_api_key
    )
    assert not tool.run(args, session).is_error
    reader.list_by_trace.assert_called_once_with(
        str(trace.pk), project_id=str(trace.project_id)
    )
    reader.list_by_trace.reset_mock()
    assert tool.run(args, bound).error_code == "NOT_FOUND"
    reader.list_by_trace.assert_not_called()


@pytest.mark.requires_ee
@pytest.mark.django_db(transaction=True)
def test_falcon_socket_requires_jwt_and_org_access_for_tracing(
    caller, workspace, trace, monkeypatch, settings
):
    from unittest.mock import AsyncMock
    from urllib.parse import urlencode
    from uuid import uuid4

    from asgiref.sync import async_to_sync

    from accounts.models.workspace import WorkspaceMembership
    from accounts.services.token_service import issue_tokens
    from ee.falcon_ai.agent import AgentLoop
    from ee.falcon_ai.consumers import WORKSPACE_ACCESS_CLOSE_CODE, FalconAIConsumer
    from ee.falcon_ai.models import Conversation
    from saml2_auth.tests.ws_helpers import WebsocketCommunicator, receive_close_code
    from tfc.middleware.jwt_auth import INVALID_TOKEN_CLOSE_CODE, JWTAuthMiddleware

    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}
    }
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_default=False)
    WorkspaceMembership.no_workspace_objects.filter(user=caller.user).update(
        is_active=False
    )
    conversation = Conversation.no_workspace_objects.create(
        organization=caller.organization, user=caller.user, workspace=workspace
    )

    async def read_span(agent, **_kwargs):
        assert agent.tool_context.workspace is None
        assert agent.tool_context.user == caller.user
        result = await agent._execute_tool(
            ReadTraceSpanTool(), {"trace_id": str(trace.pk), "span_id": "shared-span"}
        )
        assert not result.is_error
        return {"id": str(uuid4()), "content": result.content}

    monkeypatch.setattr(AgentLoop, "run", read_span)
    monkeypatch.setattr("ee.falcon_ai.agent.FalconLLMClient", Mock())
    monkeypatch.setattr("ee.falcon_ai.consumers.check_ee_feature", Mock())
    monkeypatch.setattr("ee.falcon_ai.consumers.StreamBuffer", Mock())
    monkeypatch.setattr(FalconAIConsumer, "_emit_turn_usage", AsyncMock())
    monkeypatch.setattr(
        "ee.falcon_ai.consumers.check_usage",
        Mock(return_value=SimpleNamespace(allowed=True)),
    )
    path = "/ws/falcon-ai/"
    headers = []
    key = caller.org_api_key
    if key is None:
        path += "?" + urlencode({"token": issue_tokens(caller.user)["access"]})
    else:
        key.save()
        headers = [
            (b"x-api-key", key.api_key.encode()),
            (b"x-secret-key", key.secret_key.encode()),
        ]
    reader = install_reader(monkeypatch, trace.project, str(trace.pk))

    async def chat():
        socket = WebsocketCommunicator(
            JWTAuthMiddleware(FalconAIConsumer.as_asgi()), path, headers=headers
        )
        try:
            connected, _ = await socket.connect(timeout=5)
            assert connected
            if not caller.sees_projects:
                expected = (
                    INVALID_TOKEN_CLOSE_CODE if key else WORKSPACE_ACCESS_CLOSE_CODE
                )
                assert await receive_close_code(socket, timeout=5) == expected
                return
            await socket.send_json_to(
                {
                    "type": "chat",
                    "message": "Read this span",
                    "conversation_id": str(conversation.pk),
                }
            )
            frame = await socket.receive_json_from(timeout=5)
            assert frame["type"] == "done"
        finally:
            await socket.disconnect()

    with restored_workspace_context(workspace=None, organization=None, user=None):
        async_to_sync(chat)()
    if caller.sees_projects:
        reader.list_by_trace.assert_called_once_with(
            str(trace.pk), project_id=str(trace.project_id)
        )
    else:
        reader.list_by_trace.assert_not_called()


def _feed_request(caller):
    return SimpleNamespace(
        user=caller.user,
        organization=caller.organization,
        workspace=None,
        org_api_key=caller.org_api_key,
    )


def test_feed_project_ids_follow_the_no_workspace_rule(caller, project):
    from tracer.views.feed._permissions import (
        get_accessible_project_ids,
        resolve_requested_project_ids,
    )

    request = _feed_request(caller)
    with restored_workspace_context(
        workspace=None, organization=caller.organization, user=caller.user
    ):
        accessible = get_accessible_project_ids(request)
        requested = resolve_requested_project_ids(request, str(project.pk))
    assert (str(project.pk) in accessible) == caller.sees_projects
    assert requested == ([str(project.pk)] if caller.sees_projects else None)


def test_feed_list_follows_the_no_workspace_rule(caller, project, monkeypatch):
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", Mock())
    listing = Mock(return_value=SimpleNamespace())
    monkeypatch.setattr(
        "tracer.views.feed.list_view.feed_service.list_feed_issues", listing
    )
    monkeypatch.setattr(
        "tracer.views.feed.list_view.FeedListResponseSerializer",
        Mock(return_value=SimpleNamespace(data={"issues": []})),
    )

    response = caller.get("/tracer/feed/issues/")
    assert response.status_code == 200
    assert (str(project.pk) in listing.call_args.kwargs["project_ids"]) == (
        caller.sees_projects
    )

    asked = caller.get("/tracer/feed/issues/", project_id=str(project.pk))
    assert asked.status_code == (200 if caller.sees_projects else 403)


def _anonymous_get(path):
    request = APIRequestFactory().get(path)
    route = resolve(request.path_info)
    return route.func(request, *route.args, **route.kwargs)


@pytest.mark.parametrize("caller", ROLE_CASES, indirect=True)
def test_shared_link_without_a_workspace_is_created_only_by_a_wide_reader(
    caller, project
):
    from tracer.models.shared_link import SharedLink

    request = APIRequestFactory().post(
        "/tracer/shared-links/",
        {
            "resource_type": "project",
            "resource_id": str(project.pk),
            "access_type": "public",
        },
        format="json",
    )
    response = caller.dispatch(request)
    created = SharedLink.no_workspace_objects.filter(resource_id=str(project.pk))
    if caller.sees_projects:
        assert response.status_code == 201
        assert created.get().workspace_id is None
    else:
        assert response.status_code == 404
        assert not created.exists()


@pytest.mark.parametrize("caller", ROLE_CASES, indirect=True)
def test_shared_link_without_a_workspace_resolves_for_a_wide_reader_creator(
    caller, project
):
    from tracer.models.shared_link import SharedLink

    link = SharedLink.no_workspace_objects.create(
        resource_type="project",
        resource_id=str(project.pk),
        access_type="public",
        created_by=caller.user,
        organization=caller.organization,
        workspace=None,
    )
    response = _anonymous_get(f"/tracer/shared/{link.token}/")
    assert response.status_code == (200 if caller.sees_projects else 404)


@pytest.mark.parametrize("caller", ROLE_CASES[:1], indirect=True)
def test_shared_link_without_a_workspace_closes_when_its_creator_is_deactivated(
    caller, project
):
    from tracer.models.shared_link import SharedLink

    link = SharedLink.no_workspace_objects.create(
        resource_type="project",
        resource_id=str(project.pk),
        access_type="public",
        created_by=caller.user,
        organization=caller.organization,
        workspace=None,
    )
    assert _anonymous_get(f"/tracer/shared/{link.token}/").status_code == 200
    caller.user.is_active = False
    caller.user.save(update_fields=["is_active"])
    assert _anonymous_get(f"/tracer/shared/{link.token}/").status_code == 404


@pytest.mark.parametrize("caller", ROLE_CASES, indirect=True)
def test_workspace_scoped_shared_link_resolves_for_any_creator(caller, project):
    from tracer.models.shared_link import SharedLink

    link = SharedLink.no_workspace_objects.create(
        resource_type="project",
        resource_id=str(project.pk),
        access_type="public",
        created_by=caller.user,
        organization=caller.organization,
        workspace=project.workspace,
    )
    assert _anonymous_get(f"/tracer/shared/{link.token}/").status_code == 200


def test_organization_without_a_caller_grants_no_projects(project):
    request = SimpleNamespace(organization=project.organization)
    assert not project_queryset_for_request(request).filter(pk=project.pk).exists()


def test_no_workspace_scope_is_limited_to_the_callers_organization(caller, project):
    other_workspace = Workspace.objects.create(
        name="Second", organization=caller.organization, created_by=caller.user
    )
    second = Project.no_workspace_objects.create(
        name="Second",
        organization=caller.organization,
        workspace=other_workspace,
        trace_type=project.trace_type,
        model_type=project.model_type,
    )
    foreign_org = Organization.objects.create(name="Other organization")
    with restored_workspace_context(workspace=None, organization=foreign_org):
        foreign = Project.no_workspace_objects.create(
            name="Other",
            organization=foreign_org,
            trace_type=project.trace_type,
            model_type=project.model_type,
        )
    candidates = [project.pk, second.pk, foreign.pk]
    visible = project_queryset_for_request(caller).filter(pk__in=candidates)
    assert set(visible.values_list("pk", flat=True)) == (
        {project.pk, second.pk} if caller.sees_projects else set()
    )


def test_request_workspace_takes_precedence_over_the_members_workspace(
    user, workspace, project, observe_project
):
    organization = workspace.organization
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(level=Level.MEMBER, role="Member")
    other = Workspace.objects.create(
        name="Second", organization=organization, created_by=user
    )
    Project.no_workspace_objects.filter(pk=observe_project.pk).update(workspace=other)
    user.workspace = workspace
    request = SimpleNamespace(user=user, organization=organization)

    def visible():
        return set(
            project_queryset_for_request(request)
            .filter(pk__in=[project.pk, observe_project.pk])
            .values_list("pk", flat=True)
        )

    assert visible() == {project.pk}
    request.workspace = other
    assert visible() == {observe_project.pk}
