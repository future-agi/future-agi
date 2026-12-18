"""Regression tests for mounted Observe public v1, Omega, trace delete/bookmark, and score analytics routes."""

import uuid
from types import SimpleNamespace

import pytest
from django.urls import resolve
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.services.workspace_membership import create_workspace_membership
from model_hub.models.ai_model import AIModel
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.develop_annotations import AnnotationsLabels
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.models.trace import Trace, TraceOverlay

pytestmark = pytest.mark.django_db


def _make_tenant(prefix: str, *, role=OrganizationRoles.ADMIN):
    org = Organization.objects.create(name=f"{prefix}-org-{uuid.uuid4().hex[:8]}")
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=org,
    )
    ws = Workspace.no_workspace_objects.create(
        name=f"{prefix}-ws-default",
        organization=org,
        is_default=True,
        created_by=user,
    )
    om = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=role,
        is_active=True,
    )
    level = (
        Level.WORKSPACE_ADMIN
        if role == OrganizationRoles.ADMIN
        else Level.WORKSPACE_MEMBER
    )
    create_workspace_membership(
        workspace=ws,
        user=user,
        role=Level.to_ws_role(level),
        level=level,
        organization_membership=om,
        is_active=True,
    )
    project = Project.no_workspace_objects.create(
        name=f"{prefix}-project",
        organization=org,
        workspace=ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    return org, ws, user, project


def _mint_api_key(org, user, *, scope: str, workspace=None):
    raw_secret = f"secret_{uuid.uuid4().hex}"
    kwargs = {
        "organization": org,
        "user": user,
        "api_key": f"pq_{uuid.uuid4().hex}",
        "secret_key": raw_secret,
        "name": f"key-{scope}-{uuid.uuid4().hex[:6]}",
        "enabled": True,
        "type": "user",
    }
    if any(f.name == "scope" for f in OrgApiKey._meta.get_fields()):
        kwargs["scope"] = scope
    if workspace is not None:
        kwargs["workspace"] = workspace
    key_obj = OrgApiKey.objects.create(**kwargs)
    return key_obj, raw_secret


def _api_key_client(key_obj, raw_secret) -> APIClient:
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key_obj.api_key,
        HTTP_X_SECRET_KEY=raw_secret,
    )
    return client


def test_all_observe_gap_routes_resolve():
    pid = str(uuid.uuid4())
    uid = str(uuid.uuid4())
    expected = {
        "/tracer/public/v1/projects/": "public-query-projects",
        f"/tracer/public/v1/projects/{pid}/runs/": "public-query-runs",
        f"/tracer/public/v1/projects/{pid}/runs/run-1/": "public-query-run-detail",
        f"/tracer/public/v1/projects/{pid}/traces/": "public-query-traces",
        f"/tracer/public/v1/projects/{pid}/traces/delete/": "public-trace-bulk-delete",
        f"/tracer/public/v1/projects/{pid}/traces/tags/": "public-trace-tags",
        f"/tracer/public/v1/projects/{pid}/traces/tr-1/": "public-query-trace-detail",
        f"/tracer/public/v1/projects/{pid}/traces/tr-1": "public-query-trace-detail-no-slash",
        f"/tracer/public/v1/projects/{pid}/threads/": "public-query-threads",
        f"/tracer/public/v1/projects/{pid}/threads/s-1/delete/": "public-session-delete",
        f"/tracer/public/v1/projects/{pid}/threads/s-1/": "public-query-thread-detail",
        f"/tracer/public/v1/projects/{pid}/exports/": "public-export-start",
        f"/tracer/public/v1/projects/{pid}/exports/{uid}/": "public-export-detail",
        f"/tracer/public/v1/projects/{pid}/export-schedules/": "public-export-schedule-list",
        f"/tracer/public/v1/projects/{pid}/automation-rules/": "public-automation-rule-list",
        f"/tracer/public/v1/projects/{pid}/eval-tasks/": "public-eval-tasks",
        f"/tracer/public/v1/projects/{pid}/metrics/daily/": "public-query-metrics-daily",
        f"/tracer/public/v1/projects/{pid}/metrics/": "public-query-metrics",
        f"/tracer/public/v1/projects/{pid}/scores/": "public-query-scores",
        f"/tracer/public/v1/projects/{pid}/datasets/{uid}/items/": "public-dataset-items",
        f"/tracer/public/v1/projects/{pid}/comments/": "public-comments",
        f"/tracer/public/v1/projects/{pid}/monitors/": "public-monitors",
        f"/tracer/public/v1/projects/{pid}/users/": "public-query-users",
        f"/tracer/public/v1/projects/{pid}/media/{uid}/": "public-media",
        "/tracer/public/v1/model-prices/": "public-model-prices",
        f"/tracer/public/v1/model-prices/{uid}/": "public-model-price-detail",
        f"/tracer/public/v1/projects/{pid}/annotation-queues/": "public-annotation-queues",
        f"/tracer/public/v1/projects/{pid}/annotation-queues/{uid}/items/": "public-annotation-queue-items",
        f"/tracer/public/v1/projects/{pid}/annotation-queues/{uid}/items/{uid}/complete/": "public-annotation-queue-item-complete",
        "/tracer/public/v1/score-configs/": "public-score-configs",
        f"/tracer/public/v1/score-configs/{uid}/": "public-score-config-detail",
        "/tracer/omega/deployments/dep-1/run-events/": "omega-deployment-run-events",
        "/tracer/omega/deployments/dep-1/run-events/outcomes/": "omega-deployment-run-event-outcomes",
        "/tracer/omega/deployments/dep-1/observe/": "omega-deployment-observe",
        "/tracer/omega/agents/agent-1/observe/": "omega-agent-observe",
        "/tracer/omega/agents/agent-1/curves/": "omega-agent-curves",
        "/tracer/score-analytics/": "score-analytics",
        f"/tracer/project/{pid}/traces/delete/": "project-traces-delete",
        f"/tracer/trace/{uid}/bookmark/": "trace-bookmark",
    }
    for path, name in expected.items():
        match = resolve(path)
        assert match.url_name == name, (
            f"{path} resolved to {match.url_name!r}, expected {name!r}"
        )


@pytest.mark.parametrize(
    "path",
    [
        "/tracer/public/v1/projects/",
        "/tracer/public/v1/score-configs/",
        "/tracer/public/v1/model-prices/",
        f"/tracer/public/v1/projects/{uuid.uuid4()}/traces/",
        f"/tracer/public/v1/projects/{uuid.uuid4()}/automation-rules/",
        f"/tracer/public/v1/projects/{uuid.uuid4()}/eval-tasks/",
        "/tracer/omega/deployments/dep-1/run-events/",
        "/tracer/omega/agents/agent-1/observe/",
        "/tracer/omega/agents/agent-1/curves/",
        "/tracer/score-analytics/",
    ],
)
def test_unauthenticated_requests_return_401_json(path):
    client = APIClient()
    response = client.get(path)
    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert "application/json" in response["Content-Type"]
    body = response.json()
    assert isinstance(body, dict)


def test_public_v1_invalid_api_key_returns_401_json():
    client = APIClient()
    client.credentials(HTTP_X_API_KEY="invalid-key", HTTP_X_SECRET_KEY="invalid-secret")
    response = client.get("/tracer/public/v1/projects/")
    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert "application/json" in response["Content-Type"]


def test_public_v1_api_key_read_vs_write_scope_and_workspace_isolation(monkeypatch):
    import tracer.views.public_query as public_query

    monkeypatch.setattr(
        public_query,
        "list_resource",
        lambda *a, **k: SimpleNamespace(data=[], next_cursor=None, has_more=False),
    )

    org_a, ws_a, user_a, project_a = _make_tenant("alpha")
    org_b, _ws_b, _user_b, project_b = _make_tenant("beta")

    # Second workspace in org_a to prove workspace pinning isolates projects
    ws_a2 = Workspace.no_workspace_objects.create(
        name="alpha-ws-2",
        organization=org_a,
        is_default=False,
        created_by=user_a,
    )
    om_a = OrganizationMembership.no_workspace_objects.get(
        user=user_a, organization=org_a
    )
    create_workspace_membership(
        workspace=ws_a2,
        user=user_a,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
        organization_membership=om_a,
        is_active=True,
    )
    project_a2 = Project.no_workspace_objects.create(
        name="alpha-project-ws2",
        organization=org_a,
        workspace=ws_a2,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )

    read_key, read_secret = _mint_api_key(
        org_a, user_a, scope="observe:read", workspace=ws_a
    )
    full_key, full_secret = _mint_api_key(org_a, user_a, scope="full", workspace=ws_a)
    read_client = _api_key_client(read_key, read_secret)
    full_client = _api_key_client(full_key, full_secret)

    # Read key sees ONLY ws_a project (neither ws_a2 nor org_b project_b)
    resp = read_client.get("/tracer/public/v1/projects/")
    assert resp.status_code == status.HTTP_200_OK, resp.content
    ids = [row["id"] for row in resp.json()["data"]]
    assert str(project_a.id) in ids
    assert str(project_a2.id) not in ids
    assert str(project_b.id) not in ids

    # Cross-org project returns 404
    assert (
        read_client.get(
            f"/tracer/public/v1/projects/{project_b.id}/traces/"
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    # Cross-workspace project returns 404 when key is pinned to ws_a
    assert (
        read_client.get(
            f"/tracer/public/v1/projects/{project_a2.id}/traces/"
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    # Own project traces read succeeds
    assert (
        read_client.get(
            f"/tracer/public/v1/projects/{project_a.id}/traces/"
        ).status_code
        == status.HTTP_200_OK
    )

    # Read-only key is refused (403) on write endpoints
    if not any(f.name == "scope" for f in OrgApiKey._meta.get_fields()):
        monkeypatch.setattr(
            OrgApiKey,
            "scope",
            property(lambda self: "observe:read" if self.id == read_key.id else "full"),
            raising=False,
        )
    assert (
        read_client.post(
            "/tracer/public/v1/score-configs/",
            {
                "name": "helpfulness",
                "type": "numeric",
                "settings": {
                    "min": 0,
                    "max": 1,
                    "step_size": 0.1,
                    "display_type": "slider",
                },
            },
            format="json",
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        read_client.post(
            f"/tracer/public/v1/projects/{project_a.id}/traces/delete/",
            {"trace_ids": [str(uuid.uuid4())], "confirm_count": 1},
            format="json",
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        read_client.post(
            f"/tracer/project/{project_a.id}/traces/delete/",
            {"trace_ids": [str(uuid.uuid4())], "confirm_count": 1},
            format="json",
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )

    # Public score-configs read & write with full key
    label = AnnotationsLabels.no_workspace_objects.create(
        organization=org_a,
        workspace=ws_a,
        name="quality",
        type="numeric",
        settings={"min": 0, "max": 1, "step_size": 0.1, "display_type": "slider"},
    )
    sc_list = read_client.get("/tracer/public/v1/score-configs/")
    assert sc_list.status_code == status.HTTP_200_OK, sc_list.content
    assert any(row["id"] == str(label.id) for row in sc_list.json()["data"])

    sc_create = full_client.post(
        "/tracer/public/v1/score-configs/",
        {
            "name": "accuracy",
            "type": "numeric",
            "settings": {"min": 0, "max": 5, "step_size": 1, "display_type": "slider"},
        },
        format="json",
    )
    assert sc_create.status_code == status.HTTP_201_CREATED, sc_create.content
    created_body = sc_create.json()
    created_rec = created_body.get("data", created_body)
    created_id = created_rec["id"]
    sc_detail = read_client.get(f"/tracer/public/v1/score-configs/{created_id}/")
    assert sc_detail.status_code == status.HTTP_200_OK, sc_detail.content
    detail_body = sc_detail.json()
    assert detail_body.get("data", detail_body)["name"] == "accuracy"

    # Public model-prices list & detail
    custom_model = CustomAIModel.no_workspace_objects.create(
        organization=org_a,
        workspace=ws_a,
        user_model_id="custom-observe-model",
        provider="openai",
        input_token_cost=1.0,
        output_token_cost=2.0,
    )
    mp_list = read_client.get("/tracer/public/v1/model-prices/")
    assert mp_list.status_code == status.HTTP_200_OK, mp_list.content
    assert any(row["id"] == str(custom_model.id) for row in mp_list.json()["data"])

    mp_detail = read_client.get(f"/tracer/public/v1/model-prices/{custom_model.id}/")
    assert mp_detail.status_code == status.HTTP_200_OK, mp_detail.content
    mp_body = mp_detail.json()
    mp_rec = mp_body.get("data", mp_body)
    assert (mp_rec.get("model_name") or mp_rec.get("name")) == "custom-observe-model"

    # Public automation-rules list works cleanly without model_hub project_automation
    ar_list = read_client.get(
        f"/tracer/public/v1/projects/{project_a.id}/automation-rules/"
    )
    assert ar_list.status_code == status.HTTP_200_OK, ar_list.content
    assert ar_list.json()["data"] == []


def test_trace_bookmark_patch_and_cross_org_isolation():
    org_a, ws_a, user_a, project_a = _make_tenant("bm-a")
    _org_b, _ws_b, _user_b, project_b = _make_tenant("bm-b")
    trace_a = Trace.objects.create(project=project_a, name="trace-a")

    key_a, secret_a = _mint_api_key(org_a, user_a, scope="full", workspace=ws_a)
    client = _api_key_client(key_a, secret_a)
    resp = client.patch(
        f"/tracer/trace/{trace_a.id}/bookmark/?project_id={project_a.id}",
        {"bookmarked": True},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert resp.json()["result"]["bookmarked"] is True
    assert (
        TraceOverlay.objects.get(
            project_id=project_a.id, trace_id=trace_a.id
        ).bookmarked
        is True
    )

    # Cross-org project returns 404
    cross = client.patch(
        f"/tracer/trace/{trace_a.id}/bookmark/?project_id={project_b.id}",
        {"bookmarked": True},
        format="json",
    )
    assert cross.status_code == status.HTTP_404_NOT_FOUND
