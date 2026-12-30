"""Canonical default-workspace and system ownership for dashboard eval pickers."""

import inspect
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import AgentDefinition, RunTest, SimulateEvalConfig
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
from tracer.serializers.dashboard import DashboardFilterValuesQuerySerializer
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.property_catalog.source_adapters import (
    CurrentDefinitionSource,
    eval_template_scope_q,
)
from tracer.services.dashboard_metrics_catalog import (
    build_metrics_catalog,
    build_metrics_catalog_page,
)
from tracer.views.dashboard import DashboardViewSet

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def tenant_workspaces(transactional_db):
    clear_workspace_context()
    organization = Organization.objects.create(name="legacy-template-scope-org")
    other_organization = Organization.objects.create(
        name="legacy-template-scope-other-org"
    )
    user = User(
        id=uuid4(),
        email=f"scope-{uuid4().hex[:8]}@example.invalid",
        name="Scope Owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    User.objects.bulk_create([user])
    default_ws = Workspace(
        name="Default WS",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    other_ws = Workspace(
        name="Secondary WS",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    foreign_ws = Workspace(
        name="Foreign WS",
        organization=other_organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    Workspace.no_workspace_objects.bulk_create([default_ws, other_ws, foreign_ws])
    default_project = Project(
        name="default-observe",
        trace_type="observe",
        model_type="generative_llm",
        organization=organization,
        workspace=default_ws,
    )
    other_project = Project(
        name="secondary-observe",
        trace_type="observe",
        model_type="generative_llm",
        organization=organization,
        workspace=other_ws,
    )
    foreign_project = Project(
        name="foreign-observe",
        trace_type="observe",
        model_type="generative_llm",
        organization=other_organization,
        workspace=foreign_ws,
    )
    Project.no_workspace_objects.bulk_create(
        [default_project, other_project, foreign_project]
    )
    return SimpleNamespace(
        organization=organization,
        other_organization=other_organization,
        user=user,
        default_ws=default_ws,
        other_ws=other_ws,
        foreign_ws=foreign_ws,
        default_project=default_project,
        other_project=other_project,
        foreign_project=foreign_project,
    )


def _create_template(
    *,
    name: str,
    organization,
    workspace,
    owner: str,
    choice: str,
):
    clear_workspace_context()
    template = EvalTemplate(
        name=name,
        organization=organization,
        workspace=workspace,
        owner=owner,
        config={"output": "choices"},
        choices=[choice],
    )
    EvalTemplate.no_workspace_objects.bulk_create([template])
    return template


def _scope(
    organization,
    workspace,
    *,
    projects=(),
    workspace_scope: bool = False,
    agent_id: str = "",
):
    return {
        "organization_id": str(organization.id),
        "workspace_id": str(workspace.id) if workspace is not None else None,
        "project_ids": [str(project.id) for project in projects],
        "workspace_scope": workspace_scope,
        "agent_definition_id": agent_id,
        "dataset_id": "",
        "principal_id": "user-1",
        "auth_id": "token-1",
        "auth_type": "session",
    }


def _resolve(scope, property_id: str, *, source_name: str = ""):
    reader = CurrentDefinitionSource(ReadDeadline.start(10_000))
    return reader.resolve(scope=scope, property_id=property_id, source=source_name)


def _filter_values(tenant, workspace, data: dict):
    serializer = DashboardFilterValuesQuerySerializer(data=data)
    assert serializer.is_valid(), serializer.errors
    request = SimpleNamespace(
        workspace=workspace,
        organization=tenant.organization,
        user=tenant.user,
        auth=None,
        query_params={},
        validated_query_data=serializer.validated_data,
    )
    endpoint = inspect.unwrap(DashboardViewSet.filter_values)
    with patch(
        "tracer.services.property_catalog.connection.PropertyCatalogReadExecutor",
        side_effect=AssertionError("configured values must not open CH"),
    ):
        response = endpoint(DashboardViewSet(), request)
    assert response.status_code == 200, response.data
    return [item["value"] for item in response.data["result"]["values"]]


def _compat_eval_ids(
    workspace,
    *,
    mode: str,
    per_eval_config: bool,
    project_ids_param: str = "",
    agent_definition_id: str = "",
    source: str = "all",
):
    deadline = ReadDeadline.start(10_000)
    if mode == "paged":
        rows, _total, _has_more = build_metrics_catalog_page(
            workspace,
            page=1,
            page_size=100,
            project_ids_param=project_ids_param,
            agent_definition_id=agent_definition_id,
            per_eval_config=per_eval_config,
            include_custom_attributes=False,
            category="eval_metric",
            source=source,
            deadline=deadline,
        )
    else:
        rows = build_metrics_catalog(
            workspace,
            project_ids_param=project_ids_param,
            agent_definition_id=agent_definition_id,
            per_eval_config=per_eval_config,
            include_custom_attributes=False,
            category="eval_metric",
            source=source,
            deadline=deadline,
        )
    return {row["name"] for row in rows}


def test_eval_template_scope_q_and_families_are_lazy_zero_db_queries(
    tenant_workspaces,
):
    t = tenant_workspaces
    source = CurrentDefinitionSource(ReadDeadline.start(10_000))
    scope = _scope(
        t.organization,
        t.default_ws,
        projects=[t.default_project],
        workspace_scope=True,
    )
    with CaptureQueriesContext(connection) as queries:
        eval_template_scope_q(t.organization.id, t.default_ws.id)
        eval_template_scope_q(t.organization.id, None, prefix="eval_template__")
        list(source._families(scope, {}))
        list(source._families(scope, {"per_eval_config": True}))
    assert len(queries) == 0


@pytest.mark.parametrize("mode", ["paged", "unpaged"])
def test_compat_simulation_catalog_scopes_templates_and_null_workspace_agents(
    tenant_workspaces, mode
):
    t = tenant_workspaces
    default_own = _create_template(
        name="sim-cat-default-own",
        organization=t.organization,
        workspace=t.default_ws,
        owner=OwnerChoices.USER.value,
        choice="SimCatDefaultOwn",
    )
    other_own = _create_template(
        name="sim-cat-other-own",
        organization=t.organization,
        workspace=t.other_ws,
        owner=OwnerChoices.USER.value,
        choice="SimCatOtherOwn",
    )
    legacy = _create_template(
        name="sim-cat-legacy",
        organization=t.organization,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="SimCatLegacy",
    )
    system_stamped = _create_template(
        name="sim-cat-system-stamped",
        organization=None,
        workspace=t.other_ws,
        owner=OwnerChoices.SYSTEM.value,
        choice="SimCatSystem",
    )
    user_orphan = _create_template(
        name="sim-cat-orphan",
        organization=None,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="SimCatOrphan",
    )

    null_ws_agent = AgentDefinition(
        agent_name="null-ws-agent",
        inbound=False,
        description="legacy agent without workspace",
        organization=t.organization,
        workspace=None,
    )
    other_agent = AgentDefinition(
        agent_name="explicit-other-agent",
        inbound=False,
        description="secondary workspace agent",
        organization=t.organization,
        workspace=t.other_ws,
    )
    AgentDefinition.no_workspace_objects.bulk_create([null_ws_agent, other_agent])

    null_agent_default_run = RunTest(
        name="null-agent-default-run",
        agent_definition=null_ws_agent,
        organization=t.organization,
        workspace=t.default_ws,
    )
    null_agent_other_run = RunTest(
        name="null-agent-other-run",
        agent_definition=null_ws_agent,
        organization=t.organization,
        workspace=t.other_ws,
    )
    other_agent_run = RunTest(
        name="other-agent-run",
        agent_definition=other_agent,
        organization=t.organization,
        workspace=t.other_ws,
    )
    RunTest.no_workspace_objects.bulk_create(
        [null_agent_default_run, null_agent_other_run, other_agent_run]
    )

    null_default_own_cfg = SimulateEvalConfig(
        name="null-agent-default-own",
        run_test=null_agent_default_run,
        eval_template=default_own,
    )
    null_default_sys_cfg = SimulateEvalConfig(
        name="null-agent-default-sys",
        run_test=null_agent_default_run,
        eval_template=system_stamped,
    )
    null_default_orphan_cfg = SimulateEvalConfig(
        name="null-agent-default-orphan",
        run_test=null_agent_default_run,
        eval_template=user_orphan,
    )
    null_other_cfg = SimulateEvalConfig(
        name="null-agent-other-ws",
        run_test=null_agent_other_run,
        eval_template=other_own,
    )
    other_own_cfg = SimulateEvalConfig(
        name="other-agent-own",
        run_test=other_agent_run,
        eval_template=other_own,
    )
    other_sys_cfg = SimulateEvalConfig(
        name="other-agent-sys",
        run_test=other_agent_run,
        eval_template=system_stamped,
    )
    other_legacy_cfg = SimulateEvalConfig(
        name="other-agent-legacy",
        run_test=other_agent_run,
        eval_template=legacy,
    )
    other_orphan_cfg = SimulateEvalConfig(
        name="other-agent-orphan",
        run_test=other_agent_run,
        eval_template=user_orphan,
    )
    SimulateEvalConfig.no_workspace_objects.bulk_create(
        [
            null_default_own_cfg,
            null_default_sys_cfg,
            null_default_orphan_cfg,
            null_other_cfg,
            other_own_cfg,
            other_sys_cfg,
            other_legacy_cfg,
            other_orphan_cfg,
        ]
    )

    # A NULL-workspace agent belongs to the active default workspace in both modes.
    default_null_ids = _compat_eval_ids(
        t.default_ws,
        mode=mode,
        per_eval_config=False,
        agent_definition_id=str(null_ws_agent.id),
        source="simulation",
    )
    assert default_null_ids == {
        str(null_default_own_cfg.id),
        str(null_default_sys_cfg.id),
    }
    other_null_ids = _compat_eval_ids(
        t.other_ws,
        mode=mode,
        per_eval_config=False,
        agent_definition_id=str(null_ws_agent.id),
        source="simulation",
    )
    assert other_null_ids == set()

    # Explicit-workspace agent admits own + canonical system templates only.
    explicit_other_ids = _compat_eval_ids(
        t.other_ws,
        mode=mode,
        per_eval_config=False,
        agent_definition_id=str(other_agent.id),
        source="simulation",
    )
    assert explicit_other_ids == {str(other_own_cfg.id), str(other_sys_cfg.id)}

    # Deactivating or deleting the default workspace revokes NULL-workspace agents.
    for mutation in (
        {"is_active": False, "deleted": False},
        {"is_active": True, "deleted": True},
    ):
        Workspace.all_objects.filter(pk=t.default_ws.pk).update(**mutation)
        revoked_ids = _compat_eval_ids(
            t.default_ws,
            mode=mode,
            per_eval_config=False,
            agent_definition_id=str(null_ws_agent.id),
            source="simulation",
        )
        assert revoked_ids == set()
