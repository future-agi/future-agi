"""Canonical default-workspace and system ownership for dashboard eval pickers."""

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptEvalConfig, PromptTemplate
from simulate.models import AgentDefinition, RunTest, SimulateEvalConfig
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.serializers.dashboard import DashboardFilterValuesQuerySerializer
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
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
        "tracer.services.clickhouse.v2.property_catalog.connection.PropertyCatalogReadExecutor",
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


def test_legacy_null_workspace_template_is_owned_by_active_default_only(
    tenant_workspaces,
):
    t = tenant_workspaces
    legacy = _create_template(
        name="legacy-null-ws",
        organization=t.organization,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="LegacyChoice",
    )
    default_cfg = CustomEvalConfig(
        name="default-legacy-cfg", project=t.default_project, eval_template=legacy
    )
    other_cfg = CustomEvalConfig(
        name="secondary-legacy-cfg", project=t.other_project, eval_template=legacy
    )
    CustomEvalConfig.no_workspace_objects.bulk_create([default_cfg, other_cfg])

    default_prompt = PromptTemplate(
        name="default-prompt", organization=t.organization, workspace=t.default_ws
    )
    other_prompt = PromptTemplate(
        name="secondary-prompt", organization=t.organization, workspace=t.other_ws
    )
    PromptTemplate.no_workspace_objects.bulk_create([default_prompt, other_prompt])
    default_prompt_cfg = PromptEvalConfig(
        name="default-prompt-cfg",
        prompt_template=default_prompt,
        eval_template=legacy,
    )
    other_prompt_cfg = PromptEvalConfig(
        name="secondary-prompt-cfg",
        prompt_template=other_prompt,
        eval_template=legacy,
    )
    PromptEvalConfig.no_workspace_objects.bulk_create(
        [default_prompt_cfg, other_prompt_cfg]
    )

    default_scope = _scope(
        t.organization,
        t.default_ws,
        projects=[t.default_project],
        workspace_scope=True,
    )
    other_scope = _scope(
        t.organization,
        t.other_ws,
        projects=[t.other_project],
        workspace_scope=True,
    )

    # Active default workspace sees legacy template across configs, templates, prompts.
    assert _resolve(default_scope, f"eval_config:{default_cfg.id}") is not None
    assert _resolve(default_scope, f"eval_template:{legacy.id}") is not None
    default_prompt_resolved = _resolve(
        default_scope,
        f"eval_config:{default_prompt_cfg.id}",
        source_name="prompts",
    )
    assert default_prompt_resolved is not None
    default_values = _filter_values(
        t,
        t.default_ws,
        {
            "metric_name": str(default_cfg.id),
            "metric_type": "eval_metric",
            "source": "traces",
            "project_ids": str(t.default_project.id),
        },
    )
    assert default_values == ["LegacyChoice"]

    # Non-default workspace must never read a legacy org template.
    assert _resolve(other_scope, f"eval_config:{other_cfg.id}") is None
    assert _resolve(other_scope, f"eval_template:{legacy.id}") is None
    other_prompt_resolved = _resolve(
        other_scope,
        f"eval_config:{other_prompt_cfg.id}",
        source_name="prompts",
    )
    assert other_prompt_resolved is None
    other_values = _filter_values(
        t,
        t.other_ws,
        {
            "metric_name": str(other_cfg.id),
            "metric_type": "eval_metric",
            "source": "traces",
            "project_ids": str(t.other_project.id),
        },
    )
    assert other_values == []

    # Inactive, soft-deleted, or unset default workspaces lose legacy ownership.
    for mutation in (
        {"is_active": False},
        {"is_active": True, "deleted": True},
        {"is_active": True, "deleted": False, "is_default": False},
    ):
        Workspace.all_objects.filter(pk=t.default_ws.pk).update(**mutation)
        assert _resolve(default_scope, f"eval_config:{default_cfg.id}") is None
        assert _resolve(default_scope, f"eval_template:{legacy.id}") is None
        revoked_values = _filter_values(
            t,
            t.default_ws,
            {
                "metric_name": str(default_cfg.id),
                "metric_type": "eval_metric",
                "source": "traces",
                "project_ids": str(t.default_project.id),
            },
        )
        assert revoked_values == []


def test_workspace_wide_eval_template_picker_excludes_legacy_in_non_default(
    tenant_workspaces,
):
    t = tenant_workspaces
    legacy = _create_template(
        name="workspace-wide-legacy",
        organization=t.organization,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="WorkspaceWideLegacy",
    )
    params = {
        "property_id": f"eval_template:{legacy.id}",
        "source": "traces",
        "page_size": 10,
    }
    assert _filter_values(t, t.default_ws, params) == ["WorkspaceWideLegacy"]
    assert _filter_values(t, t.other_ws, params) == []


def test_linked_picker_requires_system_owner_for_shared_choices(tenant_workspaces):
    t = tenant_workspaces
    user_orphan = _create_template(
        name="user-orphan-null-ws",
        organization=None,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="OrphanSecret",
    )
    user_foreign_ws = _create_template(
        name="user-orphan-other-ws",
        organization=None,
        workspace=t.other_ws,
        owner=OwnerChoices.USER.value,
        choice="ForeignWsOrphan",
    )
    orphan_cfg = CustomEvalConfig(
        name="orphan-cfg", project=t.default_project, eval_template=user_orphan
    )
    foreign_ws_cfg = CustomEvalConfig(
        name="foreign-ws-orphan-cfg",
        project=t.default_project,
        eval_template=user_foreign_ws,
    )
    CustomEvalConfig.no_workspace_objects.bulk_create([orphan_cfg, foreign_ws_cfg])

    agent = AgentDefinition(
        agent_name="orphan-sim-agent",
        inbound=False,
        description="test",
        organization=t.organization,
        workspace=t.default_ws,
    )
    AgentDefinition.no_workspace_objects.bulk_create([agent])
    run = RunTest(
        name="orphan-sim-run",
        agent_definition=agent,
        organization=t.organization,
        workspace=t.default_ws,
    )
    RunTest.no_workspace_objects.bulk_create([run])
    sim_orphan = SimulateEvalConfig(
        name="sim-orphan-cfg", run_test=run, eval_template=user_orphan
    )
    SimulateEvalConfig.no_workspace_objects.bulk_create([sim_orphan])

    scope = _scope(
        t.organization,
        t.default_ws,
        projects=[t.default_project],
        workspace_scope=True,
        agent_id=str(agent.id),
    )
    for tmpl, cfg in ((user_orphan, orphan_cfg), (user_foreign_ws, foreign_ws_cfg)):
        assert _resolve(scope, f"eval_config:{cfg.id}") is None
        assert _resolve(scope, f"eval_template:{tmpl.id}") is None
        stable_values = _filter_values(
            t,
            t.default_ws,
            {
                "property_id": f"eval_config:{cfg.id}",
                "source": "traces",
                "project_ids": str(t.default_project.id),
                "page_size": 10,
            },
        )
        assert stable_values == []
        legacy_values = _filter_values(
            t,
            t.default_ws,
            {
                "metric_name": str(cfg.id),
                "metric_type": "eval_metric",
                "source": "traces",
                "project_ids": str(t.default_project.id),
            },
        )
        assert legacy_values == []

    sim_resolved = _resolve(
        scope, f"eval_config:{sim_orphan.id}", source_name="simulation"
    )
    assert sim_resolved is None
    sim_values = _filter_values(
        t,
        t.default_ws,
        {
            "source": "simulation",
            "metric_name": str(sim_orphan.id),
            "metric_type": "eval_metric",
            "page_size": 10,
        },
    )
    assert sim_values == []


def test_explicit_workspace_ownership_rejects_deactivated_and_deleted_workspace(
    tenant_workspaces,
):
    t = tenant_workspaces
    owned = _create_template(
        name="explicit-secondary",
        organization=t.organization,
        workspace=t.other_ws,
        owner=OwnerChoices.USER.value,
        choice="SecondaryOwned",
    )
    cfg = CustomEvalConfig(
        name="explicit-secondary-cfg", project=t.other_project, eval_template=owned
    )
    CustomEvalConfig.no_workspace_objects.bulk_create([cfg])

    agent = AgentDefinition(
        agent_name="secondary-agent",
        inbound=False,
        description="test",
        organization=t.organization,
        workspace=t.other_ws,
    )
    AgentDefinition.no_workspace_objects.bulk_create([agent])
    run = RunTest(
        name="secondary-run",
        agent_definition=agent,
        organization=t.organization,
        workspace=t.other_ws,
    )
    RunTest.no_workspace_objects.bulk_create([run])
    sim_cfg = SimulateEvalConfig(
        name="secondary-sim-cfg", run_test=run, eval_template=owned
    )
    SimulateEvalConfig.no_workspace_objects.bulk_create([sim_cfg])

    scope = _scope(
        t.organization,
        t.other_ws,
        projects=[t.other_project],
        workspace_scope=True,
        agent_id=str(agent.id),
    )

    assert _resolve(scope, f"eval_config:{cfg.id}") is not None
    assert _resolve(scope, f"eval_template:{owned.id}") is not None
    initial_sim_values = _filter_values(
        t,
        t.other_ws,
        {
            "source": "simulation",
            "metric_name": str(sim_cfg.id),
            "metric_type": "eval_metric",
            "page_size": 10,
        },
    )
    assert initial_sim_values == ["SecondaryOwned"]

    for mutation in (
        {"is_active": False, "deleted": False},
        {"is_active": True, "deleted": True},
    ):
        Workspace.all_objects.filter(pk=t.other_ws.pk).update(**mutation)
        assert not EvalTemplate.no_workspace_objects.filter(
            eval_template_scope_q(t.organization.id, t.other_ws.id),
            pk=owned.pk,
        ).exists()
        assert _resolve(scope, f"eval_config:{cfg.id}") is None
        assert _resolve(scope, f"eval_template:{owned.id}") is None
        observe_values = _filter_values(
            t,
            t.other_ws,
            {
                "metric_name": str(cfg.id),
                "metric_type": "eval_metric",
                "source": "traces",
                "project_ids": str(t.other_project.id),
            },
        )
        assert observe_values == []
        sim_values = _filter_values(
            t,
            t.other_ws,
            {
                "source": "simulation",
                "metric_name": str(sim_cfg.id),
                "metric_type": "eval_metric",
                "page_size": 10,
            },
        )
        assert sim_values == []


def test_no_workspace_request_resolves_active_default_ownership(tenant_workspaces):
    t = tenant_workspaces
    default_owned = _create_template(
        name="default-ws-owned",
        organization=t.organization,
        workspace=t.default_ws,
        owner=OwnerChoices.USER.value,
        choice="DefaultOwned",
    )
    legacy_org = _create_template(
        name="legacy-org-owned",
        organization=t.organization,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="LegacyOwned",
    )
    sibling_owned = _create_template(
        name="sibling-ws-owned",
        organization=t.organization,
        workspace=t.other_ws,
        owner=OwnerChoices.USER.value,
        choice="SiblingOwned",
    )
    system_global = _create_template(
        name="system-global-owned",
        organization=None,
        workspace=t.other_ws,
        owner=OwnerChoices.SYSTEM.value,
        choice="SystemGlobal",
    )
    user_orphan = _create_template(
        name="user-orphan-owned",
        organization=None,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="OrphanOwned",
    )

    default_cfg = CustomEvalConfig(
        name="no-ws-default-cfg",
        project=t.default_project,
        eval_template=default_owned,
    )
    sibling_cfg = CustomEvalConfig(
        name="no-ws-sibling-cfg",
        project=t.other_project,
        eval_template=sibling_owned,
    )
    CustomEvalConfig.no_workspace_objects.bulk_create([default_cfg, sibling_cfg])

    all_ids = [
        default_owned.id,
        legacy_org.id,
        sibling_owned.id,
        system_global.id,
        user_orphan.id,
    ]
    visible_ids = set(
        EvalTemplate.no_workspace_objects.filter(
            eval_template_scope_q(t.organization.id, None),
            id__in=all_ids,
        ).values_list("id", flat=True)
    )
    assert visible_ids == {default_owned.id, legacy_org.id, system_global.id}

    no_ws_scope = _scope(t.organization, None, workspace_scope=True)
    assert _resolve(no_ws_scope, f"eval_template:{default_owned.id}") is not None
    assert _resolve(no_ws_scope, f"eval_template:{legacy_org.id}") is not None
    assert _resolve(no_ws_scope, f"eval_template:{sibling_owned.id}") is None
    default_values = _filter_values(
        t,
        None,
        {
            "metric_name": str(default_cfg.id),
            "metric_type": "eval_metric",
            "source": "traces",
        },
    )
    assert default_values == ["DefaultOwned"]
    sibling_values = _filter_values(
        t,
        None,
        {
            "metric_name": str(sibling_cfg.id),
            "metric_type": "eval_metric",
            "source": "traces",
        },
    )
    assert sibling_values == []

    # Deactivating or deleting the default workspace removes active-default ownership.
    for mutation in (
        {"is_active": False, "deleted": False},
        {"is_active": True, "deleted": True},
    ):
        Workspace.all_objects.filter(pk=t.default_ws.pk).update(**mutation)
        remaining_ids = set(
            EvalTemplate.no_workspace_objects.filter(
                eval_template_scope_q(t.organization.id, None),
                id__in=all_ids,
            ).values_list("id", flat=True)
        )
        assert remaining_ids == {system_global.id}


def test_simulation_picker_enforces_ownership_and_preserves_canonical_system_choice(
    tenant_workspaces,
):
    t = tenant_workspaces
    legacy = _create_template(
        name="sim-legacy-null-ws",
        organization=t.organization,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="SimLegacy",
    )
    system_other_ws = _create_template(
        name="sim-system-stamped-other-ws",
        organization=None,
        workspace=t.other_ws,
        owner=OwnerChoices.SYSTEM.value,
        choice="SimSystemStamped",
    )
    system_null_ws = _create_template(
        name="sim-system-null-ws",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        choice="SimSystemGlobal",
    )
    sibling_user = _create_template(
        name="sim-sibling-user",
        organization=t.organization,
        workspace=t.other_ws,
        owner=OwnerChoices.USER.value,
        choice="SimSiblingUser",
    )

    default_agent = AgentDefinition(
        agent_name="sim-default-agent",
        inbound=False,
        description="test",
        organization=t.organization,
        workspace=t.default_ws,
    )
    other_agent = AgentDefinition(
        agent_name="sim-other-agent",
        inbound=False,
        description="test",
        organization=t.organization,
        workspace=t.other_ws,
    )
    AgentDefinition.no_workspace_objects.bulk_create([default_agent, other_agent])
    default_run = RunTest(
        name="sim-default-run",
        agent_definition=default_agent,
        organization=t.organization,
        workspace=t.default_ws,
    )
    other_run = RunTest(
        name="sim-other-run",
        agent_definition=other_agent,
        organization=t.organization,
        workspace=t.other_ws,
    )
    RunTest.no_workspace_objects.bulk_create([default_run, other_run])

    default_legacy_cfg = SimulateEvalConfig(
        name="default-legacy-sim", run_test=default_run, eval_template=legacy
    )
    other_legacy_cfg = SimulateEvalConfig(
        name="other-legacy-sim", run_test=other_run, eval_template=legacy
    )
    default_sys_stamped_cfg = SimulateEvalConfig(
        name="default-sys-stamped-sim",
        run_test=default_run,
        eval_template=system_other_ws,
    )
    default_sys_null_cfg = SimulateEvalConfig(
        name="default-sys-null-sim", run_test=default_run, eval_template=system_null_ws
    )
    default_sibling_cfg = SimulateEvalConfig(
        name="default-sibling-sim", run_test=default_run, eval_template=sibling_user
    )
    SimulateEvalConfig.no_workspace_objects.bulk_create(
        [
            default_legacy_cfg,
            other_legacy_cfg,
            default_sys_stamped_cfg,
            default_sys_null_cfg,
            default_sibling_cfg,
        ]
    )

    def sim_values(ws, cfg):
        return _filter_values(
            t,
            ws,
            {
                "source": "simulation",
                "metric_name": str(cfg.id),
                "metric_type": "eval_metric",
                "page_size": 10,
            },
        )

    assert sim_values(t.default_ws, default_legacy_cfg) == ["SimLegacy"]
    assert sim_values(t.other_ws, other_legacy_cfg) == []
    assert sim_values(t.default_ws, default_sys_stamped_cfg) == ["SimSystemStamped"]
    assert sim_values(t.default_ws, default_sys_null_cfg) == ["SimSystemGlobal"]
    assert sim_values(t.default_ws, default_sibling_cfg) == []

    default_scope = _scope(t.organization, t.default_ws, agent_id=str(default_agent.id))
    other_scope = _scope(t.organization, t.other_ws, agent_id=str(other_agent.id))
    resolved_sys = _resolve(
        default_scope,
        f"eval_config:{default_sys_stamped_cfg.id}",
        source_name="simulation",
    )
    assert resolved_sys is not None
    resolved_other_legacy = _resolve(
        other_scope, f"eval_config:{other_legacy_cfg.id}", source_name="simulation"
    )
    assert resolved_other_legacy is None


@pytest.mark.parametrize("mode", ["paged", "unpaged"])
def test_compat_trace_catalog_scopes_choices_and_keeps_linked_system_templates(
    tenant_workspaces, mode
):
    t = tenant_workspaces
    default_own = _create_template(
        name="compat-default-own",
        organization=t.organization,
        workspace=t.default_ws,
        owner=OwnerChoices.USER.value,
        choice="DefaultOwn",
    )
    other_own = _create_template(
        name="compat-other-own",
        organization=t.organization,
        workspace=t.other_ws,
        owner=OwnerChoices.USER.value,
        choice="OtherOwn",
    )
    legacy = _create_template(
        name="compat-legacy",
        organization=t.organization,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="CompatLegacy",
    )
    system_stamped = _create_template(
        name="compat-system-stamped",
        organization=None,
        workspace=t.other_ws,
        owner=OwnerChoices.SYSTEM.value,
        choice="CompatSystem",
    )
    user_orphan = _create_template(
        name="compat-user-orphan",
        organization=None,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="CompatOrphan",
    )

    default_own_cfg = CustomEvalConfig(
        name="d-own", project=t.default_project, eval_template=default_own
    )
    default_legacy_cfg = CustomEvalConfig(
        name="d-legacy", project=t.default_project, eval_template=legacy
    )
    default_system_cfg = CustomEvalConfig(
        name="d-system", project=t.default_project, eval_template=system_stamped
    )
    default_orphan_cfg = CustomEvalConfig(
        name="d-orphan", project=t.default_project, eval_template=user_orphan
    )
    default_other_cfg = CustomEvalConfig(
        name="d-other", project=t.default_project, eval_template=other_own
    )
    other_own_cfg = CustomEvalConfig(
        name="o-own", project=t.other_project, eval_template=other_own
    )
    other_legacy_cfg = CustomEvalConfig(
        name="o-legacy", project=t.other_project, eval_template=legacy
    )
    other_system_cfg = CustomEvalConfig(
        name="o-system", project=t.other_project, eval_template=system_stamped
    )
    other_orphan_cfg = CustomEvalConfig(
        name="o-orphan", project=t.other_project, eval_template=user_orphan
    )
    CustomEvalConfig.no_workspace_objects.bulk_create(
        [
            default_own_cfg,
            default_legacy_cfg,
            default_system_cfg,
            default_orphan_cfg,
            default_other_cfg,
            other_own_cfg,
            other_legacy_cfg,
            other_system_cfg,
            other_orphan_cfg,
        ]
    )

    analytics = MagicMock()
    analytics.get_eval_config_ids_for_candidates_ch.return_value = []
    with patch(
        "tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService",
        return_value=analytics,
    ):
        # Workspace-wide template list keeps linked system templates and enforces
        # default-workspace ownership for legacy NULL-workspace templates.
        default_tmpls = _compat_eval_ids(t.default_ws, mode=mode, per_eval_config=False)
        assert default_tmpls == {
            str(default_own.id),
            str(legacy.id),
            str(system_stamped.id),
        }
        other_tmpls = _compat_eval_ids(t.other_ws, mode=mode, per_eval_config=False)
        assert other_tmpls == {str(other_own.id), str(system_stamped.id)}

        # Workspace-wide per_eval_config list applies the same predicate.
        default_cfgs = _compat_eval_ids(t.default_ws, mode=mode, per_eval_config=True)
        assert default_cfgs == {
            str(default_own_cfg.id),
            str(default_legacy_cfg.id),
            str(default_system_cfg.id),
        }
        other_cfgs = _compat_eval_ids(t.other_ws, mode=mode, per_eval_config=True)
        assert other_cfgs == {str(other_own_cfg.id), str(other_system_cfg.id)}

        # Explicit project scope enforces template ownership in both modes.
        proj_tmpls = _compat_eval_ids(
            t.other_ws,
            mode=mode,
            per_eval_config=False,
            project_ids_param=str(t.other_project.id),
        )
        assert proj_tmpls == {str(other_own.id), str(system_stamped.id)}
        proj_cfgs = _compat_eval_ids(
            t.other_ws,
            mode=mode,
            per_eval_config=True,
            project_ids_param=str(t.other_project.id),
        )
        assert proj_cfgs == {str(other_own_cfg.id), str(other_system_cfg.id)}


def test_unpaged_project_template_catalog_scopes_used_configs(tenant_workspaces):
    t = tenant_workspaces
    legacy = _create_template(
        name="unpaged-used-legacy",
        organization=t.organization,
        workspace=None,
        owner=OwnerChoices.USER.value,
        choice="LegacyUsed",
    )
    system_stamped = _create_template(
        name="unpaged-used-system",
        organization=None,
        workspace=t.default_ws,
        owner=OwnerChoices.SYSTEM.value,
        choice="SystemUsed",
    )
    foreign_tmpl = _create_template(
        name="unpaged-used-foreign",
        organization=t.other_organization,
        workspace=t.foreign_ws,
        owner=OwnerChoices.USER.value,
        choice="ForeignUsed",
    )
    other_legacy_cfg = CustomEvalConfig(
        name="used-legacy-cfg", project=t.other_project, eval_template=legacy
    )
    other_system_cfg = CustomEvalConfig(
        name="used-system-cfg", project=t.other_project, eval_template=system_stamped
    )
    foreign_cfg = CustomEvalConfig(
        name="used-foreign-cfg", project=t.foreign_project, eval_template=foreign_tmpl
    )
    CustomEvalConfig.no_workspace_objects.bulk_create(
        [other_legacy_cfg, other_system_cfg, foreign_cfg]
    )

    analytics = MagicMock()
    analytics.get_eval_config_ids_for_candidates_ch.return_value = [
        str(other_legacy_cfg.id),
        str(other_system_cfg.id),
        str(foreign_cfg.id),
    ]
    with patch(
        "tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService",
        return_value=analytics,
    ):
        ids = _compat_eval_ids(
            t.other_ws,
            mode="unpaged",
            per_eval_config=False,
            project_ids_param=str(t.other_project.id),
        )

    assert ids == {str(system_stamped.id)}
    candidate_ids = analytics.get_eval_config_ids_for_candidates_ch.call_args.args[0]
    assert candidate_ids == [str(other_system_cfg.id)]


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
