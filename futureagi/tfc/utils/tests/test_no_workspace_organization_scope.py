"""Organization scoping when an organization context has no bound workspace.

Covers:
1. ``BaseModelManager`` and ``AllObjectsManager`` limiting workspace-scoped
   models to the bound organization (all workspaces of that organization plus
   legacy null-workspace rows) when ``workspace=None``, while staying
   compatible with PostgreSQL ``SELECT FOR UPDATE`` and leaving unbound
   management/task contexts unchanged.
2. Explicit organization filters on simulator/run-test endpoints and real
   Bearer-token requests for an organization Admin with no default workspace.
3. URLconf load guards rejecting org-only contexts and clearing/restoring
   them cleanly for in-process callers.
4. Eliminating import-time ``BaseModelManager`` class-level ``queryset``
   definitions on workspace-scoped view classes, backed by a static AST guard.
"""

from __future__ import annotations

import ast
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import transaction
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from mcp_server.api_executor import (
    ensure_urlconf_loaded,
    load_urlconf_outside_workspace,
)
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.views.annotation_queues import AnnotationQueueViewSet, QueueItemViewSet
from model_hub.views.dataset_optimization import DatasetOptimizationViewSet
from model_hub.views.kb import KnowledgeBaseViewSet
from model_hub.views.optimize_dataset import OptimizeDatasetList
from model_hub.views.prompt_template import (
    PromptExecutionViewSet,
    PromptTemplateViewSet,
)
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import TestExecution
from simulate.views.alk_simulate_ingestion import ALKSimulateIngestionViewSet
from simulate.views.run_test import RunTestExecutionView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_organization,
    get_current_workspace,
    no_workspace_access_bound,
    set_workspace_context,
)
from tfc.tests.sign_in import sign_in
from tfc.utils.base_model import BaseModelManager, _has_db_field
from tracer.models.dashboard import Dashboard

pytestmark = pytest.mark.django_db

ALK_BASE = "/simulate/api/alk-simulate"
FUTUREAGI_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _clean_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def _create_org_admin(organization: Organization, prefix: str) -> User:
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=f"Synthetic {prefix}",
        organization=organization,
        organization_role=OrganizationRoles.ADMIN,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    return user


def _create_workspace(
    organization: Organization,
    creator: User,
    name: str,
    *,
    is_default: bool = False,
) -> Workspace:
    return Workspace.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=is_default,
        is_active=True,
        created_by=creator,
    )


def _create_simulator(
    organization: Organization,
    workspace: Workspace | None,
    name: str,
) -> SimulatorAgent:
    return SimulatorAgent.no_workspace_objects.create(
        name=name,
        prompt="You are a synthetic customer.",
        voice_provider="livekit",
        voice_name="synthetic-voice",
        model="gpt-4o",
        initial_message="Hello!",
        organization=organization,
        workspace=workspace,
    )


def _create_agent_and_run_test(
    organization: Organization,
    workspace: Workspace | None,
    simulator: SimulatorAgent,
) -> tuple[RunTest, Scenarios]:
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name=f"Agent-{uuid.uuid4().hex[:6]}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12813716796",
        inbound=True,
        description="Synthetic agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.no_workspace_objects.create(
        name=f"Scenario-{uuid.uuid4().hex[:6]}",
        description="Synthetic scenario",
        source="synthetic",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        simulator_agent=simulator,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.no_workspace_objects.create(
        name=f"RunTest-{uuid.uuid4().hex[:6]}",
        description="Synthetic run test",
        agent_definition=agent,
        simulator_agent=simulator,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    return run_test, scenario


def test_org_bound_without_workspace_scopes_objects_and_all_objects():
    """With workspace=None and an organization bound, workspace-scoped
    managers return only that organization's rows and still support locks."""
    org_a = Organization.objects.create(name="Org Scope A")
    org_b = Organization.objects.create(name="Org Scope B")
    admin_a = _create_org_admin(org_a, "admin-a")
    admin_b = _create_org_admin(org_b, "admin-b")
    ws_a1 = _create_workspace(org_a, admin_a, "ws-a1", is_default=True)
    ws_a2 = _create_workspace(org_a, admin_a, "ws-a2", is_default=False)
    ws_b = _create_workspace(org_b, admin_b, "ws-b", is_default=True)

    # 1. Non-nullable organization + nullable workspace (Scenarios)
    sc_a1 = Scenarios.no_workspace_objects.create(
        name="A default ws", source="synthetic", organization=org_a, workspace=ws_a1
    )
    sc_a2 = Scenarios.no_workspace_objects.create(
        name="A team ws", source="synthetic", organization=org_a, workspace=ws_a2
    )
    sc_a_legacy = Scenarios.no_workspace_objects.create(
        name="A legacy", source="synthetic", organization=org_a, workspace=None
    )
    sc_a_deleted = Scenarios.no_workspace_objects.create(
        name="A deleted",
        source="synthetic",
        organization=org_a,
        workspace=ws_a2,
        deleted=True,
    )
    sc_b = Scenarios.no_workspace_objects.create(
        name="B ws", source="synthetic", organization=org_b, workspace=ws_b
    )
    sc_b_legacy = Scenarios.no_workspace_objects.create(
        name="B legacy", source="synthetic", organization=org_b, workspace=None
    )
    sc_b_deleted = Scenarios.no_workspace_objects.create(
        name="B deleted",
        source="synthetic",
        organization=org_b,
        workspace=ws_b,
        deleted=True,
    )

    # 2. Nullable organization + nullable workspace (EvalTemplate)
    tpl_a = EvalTemplate.no_workspace_objects.create(
        name=f"tpl-a-{uuid.uuid4().hex[:6]}",
        organization=org_a,
        workspace=ws_a2,
        owner=OwnerChoices.USER.value,
    )
    tpl_a_legacy = EvalTemplate.no_workspace_objects.create(
        name=f"tpl-a-leg-{uuid.uuid4().hex[:6]}",
        organization=org_a,
        workspace=None,
        owner=OwnerChoices.USER.value,
    )
    tpl_b = EvalTemplate.no_workspace_objects.create(
        name=f"tpl-b-{uuid.uuid4().hex[:6]}",
        organization=org_b,
        workspace=ws_b,
        owner=OwnerChoices.USER.value,
    )
    tpl_system = EvalTemplate.no_workspace_objects.create(
        name=f"tpl-sys-{uuid.uuid4().hex[:6]}",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
    )

    # 3. Workspace-only model with no organization FK (Dashboard)
    dash_a = Dashboard.no_workspace_objects.create(
        name="Dash A", workspace=ws_a2, created_by=admin_a
    )
    dash_b = Dashboard.no_workspace_objects.create(
        name="Dash B", workspace=ws_b, created_by=admin_b
    )

    all_scenario_ids = [
        sc_a1.pk,
        sc_a2.pk,
        sc_a_legacy.pk,
        sc_a_deleted.pk,
        sc_b.pk,
        sc_b_legacy.pk,
        sc_b_deleted.pk,
    ]
    all_tpl_ids = [tpl_a.pk, tpl_a_legacy.pk, tpl_b.pk, tpl_system.pk]
    all_dash_ids = [dash_a.pk, dash_b.pk]

    set_workspace_context(
        workspace=None,
        organization=org_a,
        no_workspace_access=False,
    )

    assert set(
        Scenarios.objects.filter(pk__in=all_scenario_ids).values_list("pk", flat=True)
    ) == {sc_a1.pk, sc_a2.pk, sc_a_legacy.pk}
    assert set(
        Scenarios.all_objects.filter(pk__in=all_scenario_ids).values_list(
            "pk", flat=True
        )
    ) == {sc_a1.pk, sc_a2.pk, sc_a_legacy.pk, sc_a_deleted.pk}

    assert set(
        EvalTemplate.objects.filter(pk__in=all_tpl_ids).values_list("pk", flat=True)
    ) == {tpl_a.pk, tpl_a_legacy.pk}
    assert set(
        Dashboard.objects.filter(pk__in=all_dash_ids).values_list("pk", flat=True)
    ) == {dash_a.pk}

    # PostgreSQL SELECT FOR UPDATE without of=("self",) must succeed.
    with transaction.atomic():
        assert Scenarios.objects.select_for_update().get(pk=sc_a2.pk).pk == sc_a2.pk
        assert EvalTemplate.objects.select_for_update().get(pk=tpl_a.pk).pk == tpl_a.pk
        assert Dashboard.objects.select_for_update().get(pk=dash_a.pk).pk == dash_a.pk

    # A malformed organization object with no pk/id fails closed.
    set_workspace_context(
        workspace=None, organization=SimpleNamespace(), no_workspace_access=False
    )
    assert not Scenarios.objects.filter(pk__in=all_scenario_ids).exists()

    # Unbound context (management commands, migrations, tasks) stays open.
    clear_workspace_context()
    assert Scenarios.objects.filter(pk=sc_b.pk).exists()
    assert EvalTemplate.objects.filter(pk=tpl_system.pk).exists()
    assert Dashboard.objects.filter(pk=dash_b.pk).exists()


def test_org_bound_without_workspace_supports_nested_in_subqueries():
    """Org-scoped querysets must work as rhs of outer __in subqueries."""
    org_a = Organization.objects.create(name="Nested Subquery Org A")
    org_b = Organization.objects.create(name="Nested Subquery Org B")
    admin_a = _create_org_admin(org_a, "nested-a")
    admin_b = _create_org_admin(org_b, "nested-b")
    ws_a = _create_workspace(org_a, admin_a, "nested-ws-a", is_default=True)
    ws_b = _create_workspace(org_b, admin_b, "nested-ws-b", is_default=True)

    sim_a = _create_simulator(org_a, ws_a, "Nested Sim A")
    sim_b = _create_simulator(org_b, ws_b, "Nested Sim B")
    run_a, _ = _create_agent_and_run_test(org_a, ws_a, sim_a)
    run_b, _ = _create_agent_and_run_test(org_b, ws_b, sim_b)

    set_workspace_context(
        workspace=None,
        organization=org_a,
        no_workspace_access=False,
    )

    visible_run_ids = set(
        RunTest.objects.filter(
            agent_definition__in=AgentDefinition.objects.all()
        ).values_list("pk", flat=True)
    )
    assert run_a.pk in visible_run_ids
    assert run_b.pk not in visible_run_ids


def test_unbound_context_skips_model_meta_field_lookup():
    """Unbound contexts must not touch model._meta before apps finish loading."""
    clear_workspace_context()
    with patch(
        "tfc.utils.base_model._has_db_field",
        side_effect=AssertionError("must not inspect _meta without tenant context"),
    ):
        Scenarios.objects.all()
        Scenarios.all_objects.all()


def test_alk_start_test_execution_rejects_foreign_simulator_for_no_ws_admin():
    """An org Admin with no default workspace authenticating via Bearer token
    cannot bind another organization's SimulatorAgent to a test execution."""
    org_a = Organization.objects.create(name="ALK Admin Org A")
    org_b = Organization.objects.create(name="ALK Admin Org B")
    admin_a = _create_org_admin(org_a, "alk-admin-a")
    admin_b = _create_org_admin(org_b, "alk-admin-b")
    # Org A intentionally has ONLY a non-default workspace, so omitting
    # X-Workspace-Id resolves workspace=None with organization=org_a.
    ws_a_team = _create_workspace(org_a, admin_a, "alk-a-team", is_default=False)
    ws_b = _create_workspace(org_b, admin_b, "alk-b-ws", is_default=True)

    own_sim = _create_simulator(org_a, ws_a_team, "Own Simulator")
    foreign_sim = _create_simulator(org_b, ws_b, "Foreign Simulator")
    run_test, _ = _create_agent_and_run_test(org_a, ws_a_team, own_sim)

    client = sign_in(admin_a, organization=org_a, workspace=None)
    url = f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/"

    with (
        patch(
            "accounts.authentication.APIKeyAuthentication."
            "_get_or_create_default_workspace",
            return_value=None,
        ),
        patch("simulate.services.alk_simulate_ingestion.notify_simulation_update"),
        patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"),
    ):
        foreign_resp = client.post(
            url, {"simulator_agent_id": str(foreign_sim.id)}, format="json"
        )
        assert foreign_resp.status_code == 400, foreign_resp.content
        execs = TestExecution.no_workspace_objects.filter(run_test=run_test)
        assert not execs.exists()

        own_resp = client.post(
            url, {"simulator_agent_id": str(own_sim.id)}, format="json"
        )
        assert own_resp.status_code == 200, own_resp.content
        exec_id = own_resp.json()["result"]["test_execution_id"]
        created = TestExecution.no_workspace_objects.get(pk=exec_id)
        assert created.simulator_agent_id == own_sim.id


def test_explicit_org_filters_reject_foreign_simulator_even_without_context():
    """Explicit organization filters in ALK ingestion and RunTest execution
    refuse foreign SimulatorAgent IDs even when no ContextVar is bound."""
    org_a = Organization.objects.create(name="Explicit Scope Org A")
    org_b = Organization.objects.create(name="Explicit Scope Org B")
    admin_a = _create_org_admin(org_a, "exp-admin-a")
    admin_b = _create_org_admin(org_b, "exp-admin-b")
    ws_a = _create_workspace(org_a, admin_a, "exp-ws-a", is_default=True)
    ws_b = _create_workspace(org_b, admin_b, "exp-ws-b", is_default=True)

    own_sim = _create_simulator(org_a, ws_a, "Own Sim")
    foreign_sim = _create_simulator(org_b, ws_b, "Foreign Sim")
    run_test, scenario = _create_agent_and_run_test(org_a, ws_a, own_sim)

    clear_workspace_context()

    # 1. ALKSimulateIngestionViewSet.start_test_execution (no ContextVar)
    factory = APIRequestFactory()
    django_req = factory.post(
        f"{ALK_BASE}/run-tests/{run_test.id}/test-executions/",
        {"simulator_agent_id": str(foreign_sim.id)},
        format="json",
    )
    django_req.organization = org_a
    django_req.workspace = None
    force_authenticate(django_req, user=admin_a)
    alk_view = ALKSimulateIngestionViewSet.as_view({"post": "start_test_execution"})
    alk_resp = alk_view(django_req, run_test_id=str(run_test.id))
    assert alk_resp.status_code == 400
    assert not TestExecution.no_workspace_objects.filter(run_test=run_test).exists()

    # 2. RunTestExecutionView._execute_with_temporal (no ContextVar)
    rt_view = RunTestExecutionView()
    with (
        patch(
            "simulate.temporal.client.start_test_execution_workflow",
            return_value="wf-temporal-1",
        ) as mock_wf,
        patch("simulate.views.run_test.build_grading_snapshot", return_value={}),
        patch(
            "simulate.services.harness_usage.is_cloud_billing_active",
            return_value=False,
        ),
    ):
        res_temporal = rt_view._execute_with_temporal(
            run_test, [str(scenario.id)], str(foreign_sim.id)
        )
    assert res_temporal["success"] is True, res_temporal
    te_temporal = TestExecution.no_workspace_objects.get(
        pk=res_temporal["execution_id"]
    )
    assert te_temporal.simulator_agent_id == own_sim.id
    assert mock_wf.call_args.kwargs["simulator_id"] is None

    # 3. RunTestExecutionView._execute_with_hosted_runner (no ContextVar)
    precreate_target = (
        "simulate.services.alk_simulate_ingestion.precreate_alk_sim_call_executions"
    )
    with (
        patch(
            "simulate.temporal.client.start_simulation_runner_workflow",
            return_value="wf-hosted-1",
        ) as mock_hosted,
        patch(precreate_target, return_value=[]),
        patch("simulate.views.run_test.build_grading_snapshot", return_value={}),
        patch.object(rt_view, "_hosted_runner_mode", return_value="chat"),
    ):
        res_hosted = rt_view._execute_with_hosted_runner(
            run_test, [str(scenario.id)], str(foreign_sim.id)
        )
    assert res_hosted["success"] is True, res_hosted
    te_hosted = TestExecution.no_workspace_objects.get(pk=res_hosted["execution_id"])
    assert te_hosted.simulator_agent_id == own_sim.id
    assert mock_hosted.call_args.kwargs["simulator_id"] is None


def test_urlconf_guard_blocks_org_only_context_and_restores_it():
    """An organization-only context (workspace=None) must not pin URLconf imports."""
    org = Organization.objects.create(name="URLconf Org")
    clear_workspace_context()
    ensure_urlconf_loaded()

    set_workspace_context(
        workspace=None, organization=org, user=None, no_workspace_access=False
    )
    with pytest.raises(RuntimeError, match="before a workspace is bound"):
        ensure_urlconf_loaded()

    load_urlconf_outside_workspace()
    assert get_current_workspace() is None
    assert get_current_organization() == org
    assert not no_workspace_access_bound()


def test_no_workspace_scoped_model_uses_class_level_objects_queryset():
    """Static AST guard: no production class may assign a class-level
    ``queryset = <Model>.objects...`` or ``<Model>.all_objects...`` on any
    workspace-scoped ``BaseModelManager`` model."""
    workspace_model_names = {
        model.__name__
        for model in apps.get_models()
        if isinstance(getattr(model, "objects", None), BaseModelManager)
        and _has_db_field(model, "workspace")
    }
    assert "AnnotationQueue" in workspace_model_names
    assert "OptimizeDataset" in workspace_model_names

    offenders: list[str] = []
    for path in sorted(FUTUREAGI_ROOT.rglob("*.py")):
        rel_path = path.relative_to(FUTUREAGI_ROOT)
        if any(
            part.startswith(".") or part in ("node_modules", "__pycache__")
            for part in rel_path.parts
        ):
            continue
        rel = rel_path.as_posix()
        if (
            "/migrations/" in rel
            or "/tests/" in rel
            or rel.startswith("tests/")
            or rel == "tracer/views/shared_link.py"
        ):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if not isinstance(stmt, ast.Assign):
                    continue
                if not any(
                    isinstance(target, ast.Name) and target.id == "queryset"
                    for target in stmt.targets
                ):
                    continue
                cur = stmt.value
                for _ in range(6):
                    if (
                        isinstance(cur, ast.Attribute)
                        and cur.attr in ("objects", "all_objects")
                        and isinstance(cur.value, ast.Name)
                    ):
                        if cur.value.id in workspace_model_names:
                            offenders.append(
                                f"{rel}:{stmt.lineno} ({node.name}): "
                                f"{cur.value.id}.{cur.attr}"
                            )
                        break
                    if not isinstance(cur, ast.Call):
                        break
                    if not isinstance(cur.func, ast.Attribute):
                        break
                    cur = cur.func.value

    assert offenders == [], f"Import-time workspace-scoped querysets: {offenders}"

    # Refactored workspace-scoped ViewSets never pin a workspace at import time.
    for view_cls in (
        AnnotationQueueViewSet,
        QueueItemViewSet,
        DatasetOptimizationViewSet,
        KnowledgeBaseViewSet,
        OptimizeDatasetList,
        PromptTemplateViewSet,
        PromptExecutionViewSet,
    ):
        if view_cls.queryset.query.is_empty():
            continue
        sql = str(view_cls.queryset.query)
        where_clause = sql.split(" WHERE ", 1)[1] if " WHERE " in sql else ""
        assert "workspace_id" not in where_clause, f"{view_cls.__name__} pinned ws"
        assert "organization_id" not in where_clause, f"{view_cls.__name__} pinned org"


def test_optimize_dataset_views_use_request_scoped_querysets():
    """OptimizeDatasetList and DatasetOptimizationViewSet expose no rows via
    class-level queryset and scope dynamically per request."""
    org_a = Organization.objects.create(name="Opt Org A")
    org_b = Organization.objects.create(name="Opt Org B")
    admin_a = _create_org_admin(org_a, "opt-admin-a")
    admin_b = _create_org_admin(org_b, "opt-admin-b")
    ws_a = _create_workspace(org_a, admin_a, "opt-ws-a", is_default=True)
    ws_b = _create_workspace(org_b, admin_b, "opt-ws-b", is_default=True)

    opt_a = OptimizeDataset.no_workspace_objects.create(
        name="Opt A",
        optimize_type=OptimizeDataset.OptimizeType.RAG_TEMPLATE,
        environment=OptimizeDataset.EnvTypes.PRODUCTION,
        version="v1",
        organization=org_a,
        workspace=ws_a,
    )
    opt_b = OptimizeDataset.no_workspace_objects.create(
        name="Opt B",
        optimize_type=OptimizeDataset.OptimizeType.RAG_TEMPLATE,
        environment=OptimizeDataset.EnvTypes.PRODUCTION,
        version="v1",
        organization=org_b,
        workspace=ws_b,
    )

    assert not OptimizeDatasetList.queryset.exists()
    assert not DatasetOptimizationViewSet.queryset.exists()

    req = Request(APIRequestFactory().get("/"))
    req.user = admin_a
    req.organization = org_a
    req.workspace = ws_a

    list_view = OptimizeDatasetList()
    list_view.request = req
    list_ids = set(list_view.get_queryset().values_list("pk", flat=True))
    assert opt_a.pk in list_ids
    assert opt_b.pk not in list_ids
