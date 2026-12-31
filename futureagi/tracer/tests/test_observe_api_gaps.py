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
        "/tracer/public/v1/projects/00000000-0000-4000-8000-000000000001/traces/",
        "/tracer/public/v1/projects/00000000-0000-4000-8000-000000000002/automation-rules/",
        "/tracer/public/v1/projects/00000000-0000-4000-8000-000000000003/eval-tasks/",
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


@pytest.mark.parametrize("role", [OrganizationRoles.ADMIN, OrganizationRoles.MEMBER])
def test_public_price_write_keeps_organization_models_read_only(role):
    """In a workspace, the public route follows the app: an organization-level
    custom model can be read, and only the workspace's own models get prices."""
    org, ws, user, _project = _make_tenant("prices", role=role)

    def custom_model(name):
        return CustomAIModel.no_workspace_objects.create(
            organization=org,
            workspace=ws,
            user_model_id=name,
            provider="openai",
            input_token_cost=1.0,
            output_token_cost=2.0,
        )

    own, shared = custom_model("own-model"), custom_model("shared-model")
    CustomAIModel.no_workspace_objects.filter(pk=shared.pk).update(workspace=None)
    client = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))

    def add_price(name):
        return client.post(
            "/tracer/public/v1/model-prices/",
            {
                "model_name": name,
                "input_price_per_million": 5,
                "output_price_per_million": 6,
            },
            format="json",
        )

    read = client.get(f"/tracer/public/v1/model-prices/{shared.id}/")
    assert read.status_code == status.HTTP_200_OK, read.content

    refused = add_price("shared-model")
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert refused.json()["code"] == "permission_denied"
    assert refused.json()["message"] == (
        "Organization-level custom models are read-only within a workspace."
    )
    shared.refresh_from_db()
    assert shared.price_history.count() == 1
    assert (shared.input_token_cost, shared.output_token_cost) == (1.0, 2.0)

    added = add_price("own-model")
    assert added.status_code == status.HTTP_201_CREATED, added.content
    assert own.price_history.count() == 2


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


def test_can_delete_traces_with_api_key_policy_present(monkeypatch):
    import sys
    from types import ModuleType

    from tracer.services.trace_delete import can_delete_traces

    class _PolicyModule(ModuleType):
        @staticmethod
        def live_membership(user_id: str, _org_id: str) -> SimpleNamespace:
            role = (
                OrganizationRoles.MEMBER_VIEW_ONLY
                if user_id == "viewer-id"
                else OrganizationRoles.ADMIN
            )
            return SimpleNamespace(role=role)

        @staticmethod
        def membership_role(membership: SimpleNamespace) -> str:
            return str(membership.role)

    monkeypatch.setitem(
        sys.modules,
        "accounts.api_key_policy",
        _PolicyModule("accounts.api_key_policy"),
    )

    workspace = object()
    project = SimpleNamespace(organization_id="org-1", workspace=workspace)
    no_workspace_project = SimpleNamespace(organization_id="org-1", workspace=None)
    viewer = SimpleNamespace(
        pk="viewer-id",
        is_authenticated=True,
        is_active=True,
        can_write_to_workspace=lambda _ws: True,
    )
    viewer_without_write = SimpleNamespace(
        pk="viewer-id",
        is_authenticated=True,
        is_active=True,
        can_write_to_workspace=lambda _ws: False,
    )
    admin = SimpleNamespace(
        pk="admin-id",
        is_authenticated=True,
        is_active=True,
        can_write_to_workspace=lambda ws: ws is workspace,
    )
    readonly_member = SimpleNamespace(
        pk="member-id",
        is_authenticated=True,
        is_active=True,
        can_write_to_workspace=lambda _ws: False,
    )

    # The workspace write check decides for a project in a workspace.
    assert can_delete_traces(viewer, project) is True
    assert can_delete_traces(viewer_without_write, project) is False
    assert can_delete_traces(admin, project) is True
    assert can_delete_traces(readonly_member, project) is False
    # With no workspace, the organization Viewer role is refused.
    assert can_delete_traces(viewer, no_workspace_project) is False
    assert can_delete_traces(admin, no_workspace_project) is True


def test_public_automation_rules_list_detail_enable_disable_with_persisted_rule(
    monkeypatch,
):
    from model_hub.models.annotation_queues import AnnotationQueue, AutomationRule
    from model_hub.models.choices import (
        AutomationRuleTriggerFrequency,
        QueueItemSourceType,
    )

    org_a, ws_a, user_a, project_a = _make_tenant("ar-a")
    _org_b, _ws_b, _user_b, project_b = _make_tenant("ar-b")

    queue_a = AnnotationQueue.no_workspace_objects.create(
        name="ar-queue-a",
        organization=org_a,
        workspace=ws_a,
        project=project_a,
        created_by=user_a,
    )
    rule = AutomationRule.no_workspace_objects.create(
        name="route-traces",
        queue=queue_a,
        source_type=QueueItemSourceType.TRACE.value,
        conditions={},
        enabled=True,
        trigger_frequency=AutomationRuleTriggerFrequency.MANUAL.value,
        organization=org_a,
        created_by=user_a,
    )

    read_key, read_secret = _mint_api_key(
        org_a, user_a, scope="observe:read", workspace=ws_a
    )
    full_key, full_secret = _mint_api_key(org_a, user_a, scope="full", workspace=ws_a)
    if not any(f.name == "scope" for f in OrgApiKey._meta.get_fields()):
        monkeypatch.setattr(
            OrgApiKey,
            "scope",
            property(lambda self: "observe:read" if self.id == read_key.id else "full"),
            raising=False,
        )
    read_client = _api_key_client(read_key, read_secret)
    full_client = _api_key_client(full_key, full_secret)

    list_resp = read_client.get(
        f"/tracer/public/v1/projects/{project_a.id}/automation-rules/"
    )
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
    rows = list_resp.json()["data"]
    assert len(rows) == 1
    assert rows[0]["id"] == str(rule.id)
    assert rows[0]["name"] == "route-traces"
    assert rows[0]["destination"] == "queue"
    assert rows[0]["queue_id"] == str(queue_a.id)
    assert rows[0]["dataset_id"] is None
    assert rows[0]["sampling_rate"] == 100.0
    assert rows[0]["enabled"] is True
    assert rows[0]["column_span_mapping"] == []

    detail_resp = read_client.get(
        f"/tracer/public/v1/projects/{project_a.id}/automation-rules/{rule.id}/"
    )
    assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content
    assert detail_resp.json()["data"]["id"] == str(rule.id)
    assert detail_resp.json()["data"]["enabled"] is True

    # Read-only key cannot switch a rule
    read_disable = read_client.post(
        f"/tracer/public/v1/projects/{project_a.id}/automation-rules/{rule.id}/disable/",
        {},
        format="json",
    )
    assert read_disable.status_code == status.HTTP_403_FORBIDDEN

    # Full key can disable and re-enable the persisted rule cleanly
    disable_resp = full_client.post(
        f"/tracer/public/v1/projects/{project_a.id}/automation-rules/{rule.id}/disable/",
        {},
        format="json",
    )
    assert disable_resp.status_code == status.HTTP_200_OK, disable_resp.content
    assert disable_resp.json()["data"]["enabled"] is False
    assert AutomationRule.no_workspace_objects.get(pk=rule.id).enabled is False

    enable_resp = full_client.post(
        f"/tracer/public/v1/projects/{project_a.id}/automation-rules/{rule.id}/enable/",
        {},
        format="json",
    )
    assert enable_resp.status_code == status.HTTP_200_OK, enable_resp.content
    assert enable_resp.json()["data"]["enabled"] is True
    assert AutomationRule.no_workspace_objects.get(pk=rule.id).enabled is True

    # Over the plan limit, enabling a rule that is on still answers 200 unchanged;
    # a rule that is off stays off.
    monkeypatch.setattr(
        "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
        lambda _rule: SimpleNamespace(allowed=False, reason="Plan limit reached"),
    )
    rule_url = f"/tracer/public/v1/projects/{project_a.id}/automation-rules/{rule.id}/"
    enabled_again = full_client.post(f"{rule_url}enable/", {}, format="json")
    assert enabled_again.status_code == status.HTTP_200_OK, enabled_again.content
    assert enabled_again.json()["data"]["enabled"] is True

    disabled = full_client.post(f"{rule_url}disable/", {}, format="json")
    assert disabled.status_code == status.HTTP_200_OK, disabled.content
    refused = full_client.post(f"{rule_url}enable/", {}, format="json")
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    assert AutomationRule.no_workspace_objects.get(pk=rule.id).enabled is False

    # Cross-org project lookup returns 404
    cross_resp = read_client.get(
        f"/tracer/public/v1/projects/{project_b.id}/automation-rules/{rule.id}/"
    )
    assert cross_resp.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("window_on", ["created_at", "updated_at"])
def test_public_scores_list_returns_own_scores_only(window_on):
    """The public scores list answers 200 in both window modes and leaves out a
    score provenanced through another organization's queue item."""
    from datetime import timedelta

    from django.utils import timezone

    from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
    from model_hub.models.score import Score

    org_a, ws_a, user_a, project_a = _make_tenant("sc-a")
    org_b, ws_b, _user_b, project_b = _make_tenant("sc-b")
    label = AnnotationsLabels.no_workspace_objects.create(
        organization=org_a,
        workspace=ws_a,
        project=project_a,
        name="quality",
        type="numeric",
        settings={"min": 0, "max": 1, "step_size": 0.1, "display_type": "slider"},
    )

    def _score(value):
        # Score.trace has no DB constraint (CH-resident traces).
        return Score.no_workspace_objects.create(
            source_type="trace",
            trace_id=uuid.uuid4(),
            label=label,
            value={"value": value},
            organization=org_a,
            workspace=ws_a,
            tracer_project_id=project_a.id,
        )

    own = _score(0.7)
    foreign = _score(0.2)
    foreign_queue = AnnotationQueue.no_workspace_objects.create(
        name="sc-foreign-queue",
        organization=org_b,
        workspace=ws_b,
        project=project_b,
    )
    foreign_item = QueueItem.no_workspace_objects.create(
        queue=foreign_queue,
        source_type="trace",
        trace_id=uuid.uuid4(),
        organization=org_b,
        workspace=ws_b,
        project=project_b,
    )
    Score.all_objects.filter(pk=foreign.pk).update(queue_item=foreign_item)

    read_key, read_secret = _mint_api_key(
        org_a, user_a, scope="observe:read", workspace=ws_a
    )
    client = _api_key_client(read_key, read_secret)
    now = timezone.now()
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    resp = client.get(
        f"/tracer/public/v1/projects/{project_a.id}/scores/",
        {
            "from": (now - timedelta(hours=1)).strftime(fmt),
            "to": (now + timedelta(hours=1)).strftime(fmt),
            "window_on": window_on,
        },
    )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    body = resp.json()
    assert [row["id"] for row in body["data"]] == [str(own.id)]
    assert body["data"][0]["value"] == 0.7
    assert body["data"][0]["deleted"] is False
    assert body["has_more"] is False


def test_public_trace_tags_answers_400_for_a_name_saved_tags_refuse(settings):
    settings.FI_SAVED_TAGS_ENABLED = True
    org, ws, user, project = _make_tenant("tag-name")
    client = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))
    trace = Trace.no_workspace_objects.create(project=project, name="tagged")

    resp = client.post(
        f"/tracer/public/v1/projects/{project.id}/traces/tags/",
        {"trace_ids": [str(trace.id)], "add": ["x" * 101]},
        format="json",
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert "at most 100 characters" in resp.content.decode()
    trace.refresh_from_db()
    assert not trace.tags


def test_public_export_error_says_what_to_change_when_a_limit_stopped_it():
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.bulk_export import EXPORT_TIMED_OUT_MESSAGE
    from tracer.views.public_query import EXPORT_FAILED_MESSAGE

    org, ws, user, project = _make_tenant("export-error")
    client = _api_key_client(
        *_mint_api_key(org, user, scope="observe:read", workspace=ws)
    )

    def error_shown_for(stored):
        job = BulkExportJob.objects.create(
            project=project,
            created_by=user,
            row_type="traces",
            status="failed",
            error=stored,
        )
        resp = client.get(f"/tracer/public/v1/projects/{project.id}/exports/{job.id}/")
        assert resp.status_code == status.HTTP_200_OK, resp.content
        return resp.json()["error"]

    assert error_shown_for(EXPORT_TIMED_OUT_MESSAGE) == EXPORT_TIMED_OUT_MESSAGE
    # Any other stored text stays private.
    assert error_shown_for("bucket acme-private refused") == EXPORT_FAILED_MESSAGE


def test_public_list_that_runs_out_of_time_suggests_a_shorter_range(monkeypatch):
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
    from tracer.views import public_query

    def out_of_time(*_args, **_kwargs):
        raise ReadDeadlineExceeded("deadline")

    monkeypatch.setattr(public_query, "list_resource", out_of_time)
    org, ws, user, project = _make_tenant("slow-read")
    client = _api_key_client(
        *_mint_api_key(org, user, scope="observe:read", workspace=ws)
    )

    resp = client.get(f"/tracer/public/v1/projects/{project.id}/runs/")

    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, resp.content
    assert public_query.READ_TOO_LONG_MESSAGE in resp.content.decode()


def test_public_queue_add_names_missing_and_unfinished_traces(monkeypatch):
    from django.utils import timezone

    from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
    from model_hub.utils.annotation_queue_helpers import (
        TRACE_IN_PROGRESS_ADD_ERROR,
        _CHTraceSource,
    )
    from model_hub.views import annotation_queues as app_queues

    org, ws, user, project = _make_tenant("queue-add")
    client = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))
    queue = AnnotationQueue.no_workspace_objects.create(
        name="public-add",
        organization=org,
        workspace=ws,
        project=project,
        created_by=user,
    )
    finished, running, missing = (str(uuid.uuid4()) for _ in range(3))
    sources = {
        ("trace", trace_id): _CHTraceSource(
            trace_id,
            SimpleNamespace(
                name="root",
                input="",
                output="",
                latency_ms=1,
                status=span_status,
                start_time=timezone.now(),
                # Neither root has an end, so only the status tells them apart.
                end_time=None,
                project_id=project.id,
            ),
        )
        for trace_id, span_status in ((finished, "OK"), (running, "UNSET"))
    }
    # The ClickHouse read; everything after it is the shipped code.
    monkeypatch.setattr(
        app_queues, "resolve_source_objects_bulk", lambda *_args, **_kwargs: sources
    )

    def add(*trace_ids):
        resp = client.post(
            f"/tracer/public/v1/projects/{project.id}/annotation-queues/"
            f"{queue.id}/items/",
            {"items": [{"object_type": "trace", "object_id": i} for i in trace_ids]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        return resp.json()

    not_found = [{"object_type": "trace", "object_id": missing}]
    unavailable = [
        {
            "object_type": "trace",
            "object_id": running,
            "reason": TRACE_IN_PROGRESS_ADD_ERROR,
        }
    ]

    # Requests that add nothing still name every object.
    assert add(missing) == {
        "added": 0,
        "unchanged": 0,
        "not_found": not_found,
        "unavailable": [],
    }
    assert add(running) == {
        "added": 0,
        "unchanged": 0,
        "not_found": [],
        "unavailable": unavailable,
    }
    assert add(finished, missing, running) == {
        "added": 1,
        "unchanged": 0,
        "not_found": not_found,
        "unavailable": unavailable,
    }
    added = QueueItem.no_workspace_objects.filter(queue=queue, deleted=False)
    assert [str(item.trace_id) for item in added] == [finished]


def test_public_model_price_post_refuses_org_level_model_from_workspace_key():
    from model_hub.models.custom_models import CustomAIModelPrice
    from model_hub.views.custom_model import ORG_LEVEL_CUSTOM_MODEL_READ_ONLY_MESSAGE

    org, ws, member, _project = _make_tenant("mp", role=OrganizationRoles.MEMBER)
    other_org, _other_ws, _other_user, _other_project = _make_tenant("mp-other")
    org_model = CustomAIModel.no_workspace_objects.create(
        organization=org,
        workspace=None,
        user_model_id="org-gpt",
        provider="custom",
        input_token_cost=1.0,
        output_token_cost=2.0,
    )
    ws_model = CustomAIModel.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        user_model_id="ws-gpt",
        provider="custom",
        input_token_cost=1.0,
        output_token_cost=2.0,
    )
    other_org_model = CustomAIModel.no_workspace_objects.create(
        organization=other_org,
        workspace=None,
        user_model_id="other-gpt",
        provider="custom",
        input_token_cost=1.0,
        output_token_cost=2.0,
    )
    key, secret = _mint_api_key(org, member, scope="full", workspace=ws)
    client = _api_key_client(key, secret)

    def _post(name):
        return client.post(
            "/tracer/public/v1/model-prices/",
            {
                "model_name": name,
                "input_price_per_million": 0,
                "output_price_per_million": 0,
            },
            format="json",
        )

    def _price_rows(model):
        return CustomAIModelPrice.objects.filter(custom_model=model).count()

    org_rows = _price_rows(org_model)
    other_org_rows = _price_rows(other_org_model)
    ws_rows = _price_rows(ws_model)

    refused = _post("org-gpt")
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert ORG_LEVEL_CUSTOM_MODEL_READ_ONLY_MESSAGE in refused.content.decode()
    assert _price_rows(org_model) == org_rows
    org_model.refresh_from_db()
    assert (org_model.input_token_cost, org_model.output_token_cost) == (1.0, 2.0)

    cross_org = _post("other-gpt")
    assert cross_org.status_code == status.HTTP_404_NOT_FOUND, cross_org.content
    assert _price_rows(other_org_model) == other_org_rows

    allowed = _post("ws-gpt")
    assert allowed.status_code == status.HTTP_201_CREATED, allowed.content
    assert _price_rows(ws_model) == ws_rows + 1

    listed = client.get("/tracer/public/v1/model-prices/")
    assert listed.status_code == status.HTTP_200_OK, listed.content
    names = {row["model_name"] for row in listed.json()["data"]}
    assert {"org-gpt", "ws-gpt"} <= names
    assert "other-gpt" not in names


def test_public_model_price_post_refuses_org_level_model_from_unbound_admin_key():
    from model_hub.models.custom_models import CustomAIModelPrice
    from model_hub.views.custom_model import ORG_LEVEL_CUSTOM_MODEL_READ_ONLY_MESSAGE

    org, _ws, admin, _project = _make_tenant("mp-admin", role=OrganizationRoles.ADMIN)
    org_model = CustomAIModel.no_workspace_objects.create(
        organization=org,
        workspace=None,
        user_model_id="org-gpt",
        provider="custom",
        input_token_cost=1.0,
        output_token_cost=2.0,
    )
    # No workspace bound: the key falls back to its user's default workspace.
    key, secret = _mint_api_key(org, admin, scope="full")
    assert key.workspace_id is None
    client = _api_key_client(key, secret)
    rows = CustomAIModelPrice.objects.filter(custom_model=org_model).count()

    resp = client.post(
        "/tracer/public/v1/model-prices/",
        {
            "model_name": "org-gpt",
            "input_price_per_million": 0,
            "output_price_per_million": 0,
        },
        format="json",
    )

    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content
    assert ORG_LEVEL_CUSTOM_MODEL_READ_ONLY_MESSAGE in resp.content.decode()
    assert CustomAIModelPrice.objects.filter(custom_model=org_model).count() == rows


@pytest.fixture
def queue_add_setup(monkeypatch):
    """A member's key, a queue of an observe project, one finished trace and
    one running trace. Sources are faked at the resolver; the add itself runs."""
    from model_hub.models.annotation_queues import AnnotationQueue
    from model_hub.views import annotation_queues as app_queues

    org, ws, user, project = _make_tenant("qadd", role=OrganizationRoles.MEMBER)
    # No created_by: saving a queue with one makes its creator a manager, and
    # each test sets the manager role itself.
    queue = AnnotationQueue.no_workspace_objects.create(
        name="qadd-queue",
        organization=org,
        workspace=ws,
        project=project,
    )
    finished, running = str(uuid.uuid4()), str(uuid.uuid4())
    statuses = {finished: "OK", running: "RUNNING"}

    def resolve(items_data, *, project_id, **_kwargs):
        return {
            (item["source_type"], item["source_id"]): SimpleNamespace(
                id=item["source_id"],
                project_id=project_id,
                root_span=SimpleNamespace(status=statuses[item["source_id"]]),
            )
            for item in items_data
            if item["source_id"] in statuses
        }

    monkeypatch.setattr(app_queues, "resolve_source_objects_bulk", resolve)
    monkeypatch.setattr(app_queues, "preview_payload_for_source", lambda *_a: None)
    client = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))
    return SimpleNamespace(
        client=client,
        user=user,
        queue=queue,
        url=(
            f"/tracer/public/v1/projects/{project.id}"
            f"/annotation-queues/{queue.id}/items/"
        ),
        finished=finished,
        running=running,
    )


def _make_queue_manager(queue, user):
    from model_hub.models.annotation_queues import (
        FULL_ACCESS_QUEUE_ROLES,
        AnnotationQueueAnnotator,
    )
    from model_hub.models.choices import AnnotatorRole

    AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=user,
        role=AnnotatorRole.MANAGER.value,
        roles=FULL_ACCESS_QUEUE_ROLES,
    )


def _add(setup, *ids):
    return setup.client.post(
        setup.url,
        {"items": [{"object_type": "trace", "object_id": i} for i in ids]},
        format="json",
    )


def _queued_trace_ids(queue):
    from model_hub.models.annotation_queues import QueueItem

    return sorted(
        str(t)
        for t in QueueItem.no_workspace_objects.filter(
            queue=queue, deleted=False
        ).values_list("trace_id", flat=True)
    )


def test_public_queue_add_reports_unknown_ids_next_to_added_ones(queue_add_setup):
    s = queue_add_setup
    _make_queue_manager(s.queue, s.user)
    unknown = str(uuid.uuid4())

    first = _add(s, s.finished, unknown)
    assert first.status_code == status.HTTP_200_OK, first.content
    assert first.json() == {
        "added": 1,
        "unchanged": 0,
        "not_found": [{"object_type": "trace", "object_id": unknown}],
        "unavailable": [],
    }

    retry = _add(s, s.finished, unknown)
    assert retry.status_code == status.HTTP_200_OK, retry.content
    assert retry.json() == {
        "added": 0,
        "unchanged": 1,
        "not_found": [{"object_type": "trace", "object_id": unknown}],
        "unavailable": [],
    }
    assert _queued_trace_ids(s.queue) == [s.finished]


def test_public_queue_add_of_only_unknown_ids_answers_200(queue_add_setup):
    s = queue_add_setup
    _make_queue_manager(s.queue, s.user)
    unknown_a, unknown_b = str(uuid.uuid4()), str(uuid.uuid4())

    resp = _add(s, unknown_a, unknown_b)

    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert resp.json() == {
        "added": 0,
        "unchanged": 0,
        "not_found": [
            {"object_type": "trace", "object_id": unknown_a},
            {"object_type": "trace", "object_id": unknown_b},
        ],
        "unavailable": [],
    }
    assert _queued_trace_ids(s.queue) == []


def test_public_queue_add_lists_running_traces_as_unavailable(queue_add_setup):
    from model_hub.utils.annotation_queue_helpers import TRACE_IN_PROGRESS_ADD_ERROR

    s = queue_add_setup
    _make_queue_manager(s.queue, s.user)
    running_ref = {
        "object_type": "trace",
        "object_id": s.running,
        "reason": TRACE_IN_PROGRESS_ADD_ERROR,
    }

    mixed = _add(s, s.finished, s.running)
    assert mixed.status_code == status.HTTP_200_OK, mixed.content
    assert mixed.json() == {
        "added": 1,
        "unchanged": 0,
        "not_found": [],
        "unavailable": [running_ref],
    }

    only_running = _add(s, s.running)
    assert only_running.status_code == status.HTTP_200_OK, only_running.content
    assert only_running.json() == {
        "added": 0,
        "unchanged": 0,
        "not_found": [],
        "unavailable": [running_ref],
    }
    assert _queued_trace_ids(s.queue) == [s.finished]


def test_public_queue_add_by_a_non_manager_keeps_the_app_403(queue_add_setup):
    s = queue_add_setup

    resp = _add(s, s.finished, str(uuid.uuid4()))

    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content
    assert "Only queue managers" in resp.content.decode()
    assert _queued_trace_ids(s.queue) == []
