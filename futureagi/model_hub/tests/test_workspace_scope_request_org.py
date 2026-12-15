"""Regression tests for fail-closed request_organization() and its callers.

When a request carries an explicit ``organization = None`` (authentication
denied or resolved no organization) or omits ``organization``,
``request_organization()`` and the ``scoped_*`` helpers must fail closed and
never fall back to the legacy ``user.organization`` FK or ambient context,
while preserving authorized default-workspace / legacy-null visibility and
background-task (``request=None``) behavior.
"""

from types import SimpleNamespace

import pytest
from rest_framework import serializers as drf_serializers
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.models.workspace import Workspace
from accounts.tests.legacy_org_helpers import member_of_b_with_fk_a, org_with_workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.column_config import ColumnConfig
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.develop_optimisation import OptimizationDataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.models.prompt_folders import PromptFolder
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.serializers.prompt_template import PromptTemplateSerializer
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    scoped_ai_model_queryset,
    scoped_column_config_for_identifier,
    scoped_column_queryset,
    scoped_dataset_queryset,
    scoped_optimization_queryset,
    scoped_optimize_dataset_queryset,
    scoped_user_eval_metric_queryset,
)
from model_hub.views.derived_variables import _prompt_version_queryset
from model_hub.views.prompt_folder import PromptFolderViewSet
from simulate.models import (
    AgentOptimiser,
    AgentOptimiserRun,
    AgentPromptOptimiserRun,
    RunTest,
    SimulatorAgent,
    TestExecution,
)
from simulate.serializers.agent_prompt_optimiser import (
    AgentPromptOptimiserRunCreateSerializer,
)
from simulate.serializers.simulator_agent import SimulatorAgentSerializer
from simulate.views.agent_prompt_optimiser import AgentPromptOptimiserRunViewSet
from simulate.views.simulator_agent import simulator_agent_queryset
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


def _ids(queryset):
    return set(queryset.values_list("id", flat=True))


@pytest.fixture(autouse=True)
def _clean_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture
def tenant_setup(db):
    clear_workspace_context()
    org_a, ws_a = org_with_workspace("Revoked Legacy Org A")
    org_b, ws_b = org_with_workspace("Active Working Org B")
    revoked_user = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)
    sibling_ws_a = Workspace.no_workspace_objects.create(
        name="Org A Sibling Workspace",
        organization=org_a,
        is_default=False,
        is_active=True,
        created_by=revoked_user,
    )
    clear_workspace_context()
    return SimpleNamespace(
        org_a=org_a,
        ws_a=ws_a,
        sibling_ws_a=sibling_ws_a,
        org_b=org_b,
        ws_b=ws_b,
        revoked_user=revoked_user,
    )


def _create_scoped_rows(organization, workspace, prefix):
    dataset = Dataset.no_workspace_objects.create(
        name=f"{prefix} dataset",
        organization=organization,
        workspace=workspace,
    )
    column = Column.no_workspace_objects.create(
        name=f"{prefix} column",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"{prefix} template",
        organization=organization,
        workspace=workspace,
        config={"output": "Pass/Fail", "required_keys": ["output"]},
        criteria="Evaluate {{output}}",
        eval_type="code",
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name=f"{prefix} metric",
        organization=organization,
        workspace=workspace,
        template=template,
        dataset=dataset,
        config={"mapping": {"output": str(column.id)}},
    )
    optimization = OptimizationDataset.no_workspace_objects.create(
        name=f"{prefix} optimization",
        optimize_type="PROMPT_TEMPLATE",
        dataset=dataset,
        column=column,
    )
    ai_model = AIModel.all_objects.create(
        user_model_id=f"{prefix}-model",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=organization,
        workspace=workspace,
    )
    optimize_dataset = OptimizeDataset.no_workspace_objects.create(
        name=f"{prefix} optimize dataset",
        organization=organization,
        workspace=workspace,
        model=ai_model,
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        status=OptimizeDataset.StatusType.COMPLETED,
        environment=OptimizeDataset.EnvTypes.TRAINING,
    )
    column_config = ColumnConfig.objects.create(
        table_name=ColumnConfig.TableName.OPTIMIZE_DATASET,
        identifier=f"{prefix}-ident",
        columns=[],
        organization=organization,
        workspace=workspace,
    )
    if workspace is None:
        assert dataset.workspace_id is None
        assert metric.workspace_id is None
        assert ai_model.workspace_id is None
        assert optimize_dataset.workspace_id is None
        assert column_config.workspace_id is None
    return SimpleNamespace(
        dataset=dataset,
        column=column,
        metric=metric,
        optimization=optimization,
        ai_model=ai_model,
        optimize_dataset=optimize_dataset,
        column_config=column_config,
    )


@pytest.mark.django_db
class TestRequestOrganizationHelper:
    def test_denied_or_missing_request_org_never_falls_back_to_user_fk_or_context(
        self, tenant_setup
    ):
        org_a = tenant_setup.org_a
        ws_a = tenant_setup.ws_a
        org_b = tenant_setup.org_b
        ws_b = tenant_setup.ws_b
        revoked_user = tenant_setup.revoked_user

        set_workspace_context(organization=org_a, workspace=ws_a)

        denied_req = SimpleNamespace(user=revoked_user, organization=None)
        missing_req = SimpleNamespace(user=revoked_user)
        denied_inner = SimpleNamespace(_authenticated_request_scope=(None, None))
        denied_scope_req = SimpleNamespace(user=revoked_user, _request=denied_inner)
        active_inner = SimpleNamespace(_authenticated_request_scope=(org_b, ws_b))
        active_scope_req = SimpleNamespace(user=revoked_user, _request=active_inner)
        active_req = SimpleNamespace(user=revoked_user, organization=org_b)

        assert request_organization(denied_req) is None
        assert request_organization(missing_req) is None
        assert request_organization(denied_scope_req) is None
        assert request_organization(active_scope_req) == org_b
        assert request_organization(active_req) == org_b
        # Non-request code (request=None) keeps reading the ambient context.
        assert request_organization(None) == org_a

        denied_ws_req = SimpleNamespace(
            user=revoked_user, organization=org_b, workspace=None
        )
        active_ws_req = SimpleNamespace(
            user=revoked_user, organization=org_b, workspace=ws_b
        )
        assert request_workspace(denied_ws_req) is None
        assert request_workspace(denied_scope_req) is None
        assert request_workspace(active_scope_req) == ws_b
        assert request_workspace(active_ws_req) == ws_b
        assert request_workspace(None) == ws_a

    def test_drf_request_honours_explicit_none_and_unset_over_legacy_fk(
        self, tenant_setup
    ):
        set_workspace_context(
            organization=tenant_setup.org_a,
            workspace=tenant_setup.ws_a,
        )

        denied = Request(APIRequestFactory().get("/"))
        denied._user = tenant_setup.revoked_user
        denied.organization = None
        assert request_organization(denied) is None

        unset = Request(APIRequestFactory().get("/"))
        unset._user = tenant_setup.revoked_user
        assert request_organization(unset) is None


@pytest.mark.django_db
class TestScopedQuerysetHelpersFailClosedAndPreserveVisibility:
    @pytest.mark.parametrize(
        "request_shape",
        ["explicit_none", "missing_attr"],
    )
    def test_all_scoped_helpers_fail_closed_without_request_organization(
        self, tenant_setup, request_shape
    ):
        default_rows = _create_scoped_rows(
            tenant_setup.org_a,
            tenant_setup.ws_a,
            "org-a-default",
        )
        _create_scoped_rows(tenant_setup.org_a, None, "org-a-legacy-null")
        _create_scoped_rows(tenant_setup.org_b, tenant_setup.ws_b, "org-b-default")

        set_workspace_context(
            organization=tenant_setup.org_a,
            workspace=tenant_setup.ws_a,
        )
        if request_shape == "explicit_none":
            request = SimpleNamespace(
                user=tenant_setup.revoked_user,
                organization=None,
                workspace=tenant_setup.ws_a,
            )
        else:
            request = SimpleNamespace(
                user=tenant_setup.revoked_user,
                workspace=tenant_setup.ws_a,
            )

        assert list(scoped_dataset_queryset(request)) == []
        assert list(scoped_column_queryset(request)) == []
        assert list(scoped_user_eval_metric_queryset(request)) == []
        assert list(scoped_optimization_queryset(request)) == []
        assert list(scoped_ai_model_queryset(request)) == []
        assert list(scoped_optimize_dataset_queryset(request)) == []
        assert (
            scoped_column_config_for_identifier(
                request,
                ColumnConfig.TableName.OPTIMIZE_DATASET,
                default_rows.column_config.identifier,
            )
            is None
        )

    def test_authorized_default_workspace_preserves_default_and_legacy_null_visibility(
        self, tenant_setup
    ):
        default_rows = _create_scoped_rows(
            tenant_setup.org_a,
            tenant_setup.ws_a,
            "vis-default",
        )
        legacy_rows = _create_scoped_rows(tenant_setup.org_a, None, "vis-legacy-null")
        sibling_rows = _create_scoped_rows(
            tenant_setup.org_a,
            tenant_setup.sibling_ws_a,
            "vis-sibling",
        )
        other_org_rows = _create_scoped_rows(
            tenant_setup.org_b,
            tenant_setup.ws_b,
            "vis-other-org",
        )

        request = SimpleNamespace(
            user=tenant_setup.revoked_user,
            organization=tenant_setup.org_a,
            workspace=tenant_setup.ws_a,
        )

        assert _ids(scoped_dataset_queryset(request)) == {
            default_rows.dataset.id,
            legacy_rows.dataset.id,
        }
        assert _ids(scoped_column_queryset(request)) == {
            default_rows.column.id,
            legacy_rows.column.id,
        }
        assert _ids(scoped_user_eval_metric_queryset(request)) == {
            default_rows.metric.id,
            legacy_rows.metric.id,
        }
        assert _ids(scoped_optimization_queryset(request)) == {
            default_rows.optimization.id,
            legacy_rows.optimization.id,
        }
        assert _ids(scoped_ai_model_queryset(request)) == {
            default_rows.ai_model.id,
            legacy_rows.ai_model.id,
        }
        assert _ids(scoped_optimize_dataset_queryset(request)) == {
            default_rows.optimize_dataset.id,
            legacy_rows.optimize_dataset.id,
        }

        table = ColumnConfig.TableName.OPTIMIZE_DATASET
        cfg_default = default_rows.column_config
        cfg_legacy = legacy_rows.column_config
        cfg_sibling = sibling_rows.column_config
        cfg_other = other_org_rows.column_config
        assert (
            scoped_column_config_for_identifier(request, table, cfg_default.identifier)
            == cfg_default
        )
        assert (
            scoped_column_config_for_identifier(request, table, cfg_legacy.identifier)
            == cfg_legacy
        )
        assert (
            scoped_column_config_for_identifier(request, table, cfg_sibling.identifier)
            is None
        )
        assert (
            scoped_column_config_for_identifier(request, table, cfg_other.identifier)
            is None
        )

        # Background-task callers (request=None) keep reading ambient context.
        set_workspace_context(
            organization=tenant_setup.org_a,
            workspace=tenant_setup.ws_a,
        )
        assert _ids(scoped_dataset_queryset(None)) == {
            default_rows.dataset.id,
            legacy_rows.dataset.id,
        }


@pytest.mark.django_db
class TestDirectRequestOrganizationCallersFailClosed:
    def _denied_request(self, tenant_setup):
        set_workspace_context(
            organization=tenant_setup.org_a,
            workspace=tenant_setup.ws_a,
        )
        return SimpleNamespace(
            user=tenant_setup.revoked_user,
            organization=None,
            workspace=tenant_setup.ws_a,
            query_params={},
        )

    def _allowed_request(self, tenant_setup):
        # Ambient context and legacy user.organization both point at Org A,
        # while the authenticated request is bound to Org B / ws_b.
        set_workspace_context(
            organization=tenant_setup.org_a,
            workspace=tenant_setup.ws_a,
        )
        return SimpleNamespace(
            user=tenant_setup.revoked_user,
            organization=tenant_setup.org_b,
            workspace=tenant_setup.ws_b,
            query_params={},
        )

    def test_derived_variables_prompt_version_queryset_fails_closed(self, tenant_setup):
        org_template = PromptTemplate.no_workspace_objects.create(
            name="Org A Prompt",
            organization=tenant_setup.org_a,
            workspace=tenant_setup.ws_a,
        )
        PromptVersion.no_workspace_objects.create(
            original_template=org_template,
            template_version="v1",
        )
        org_b_template = PromptTemplate.no_workspace_objects.create(
            name="Org B Prompt",
            organization=tenant_setup.org_b,
            workspace=tenant_setup.ws_b,
        )
        org_b_version = PromptVersion.no_workspace_objects.create(
            original_template=org_b_template,
            template_version="v1",
        )
        sample_template = PromptTemplate.no_workspace_objects.create(
            name="Sample Prompt",
            organization=None,
            workspace=None,
        )
        PromptVersion.no_workspace_objects.create(
            original_template=sample_template,
            template_version="v1",
        )

        denied_request = self._denied_request(tenant_setup)
        assert list(_prompt_version_queryset(denied_request, org_template.id)) == []
        assert list(_prompt_version_queryset(denied_request, sample_template.id)) == []

        allowed_request = self._allowed_request(tenant_setup)
        assert _ids(_prompt_version_queryset(allowed_request, org_b_template.id)) == {
            org_b_version.id
        }
        assert list(_prompt_version_queryset(allowed_request, org_template.id)) == []

    def test_prompt_folder_viewset_and_serializer_fail_closed(self, tenant_setup):
        org_folder = PromptFolder.no_workspace_objects.create(
            name="Org A Folder",
            organization=tenant_setup.org_a,
            workspace=tenant_setup.ws_a,
            is_sample=False,
        )
        org_b_folder = PromptFolder.no_workspace_objects.create(
            name="Org B Folder",
            organization=tenant_setup.org_b,
            workspace=tenant_setup.ws_b,
            is_sample=False,
        )
        sample_folder = PromptFolder.no_workspace_objects.create(
            name="Sample Folder",
            organization=None,
            workspace=None,
            is_sample=True,
        )

        denied_request = self._denied_request(tenant_setup)
        view = PromptFolderViewSet()
        view.request = denied_request
        assert list(view.get_queryset()) == []

        serializer = PromptTemplateSerializer(context={"request": denied_request})
        with pytest.raises(drf_serializers.ValidationError):
            serializer.validate_prompt_folder(org_folder)

        allowed_request = self._allowed_request(tenant_setup)
        view.request = allowed_request
        allowed_folder_ids = _ids(view.get_queryset())
        assert org_b_folder.id in allowed_folder_ids
        assert sample_folder.id in allowed_folder_ids
        assert org_folder.id not in allowed_folder_ids

        allowed_serializer = PromptTemplateSerializer(
            context={"request": allowed_request}
        )
        assert allowed_serializer.validate_prompt_folder(org_b_folder) == org_b_folder
        with pytest.raises(drf_serializers.ValidationError):
            allowed_serializer.validate_prompt_folder(org_folder)

    def test_simulator_agent_queryset_and_serializer_create_fail_closed(
        self, tenant_setup
    ):
        org_a_agent = SimulatorAgent.no_workspace_objects.create(
            name="Org A Simulator",
            prompt="Be helpful",
            voice_provider="openai",
            voice_name="alloy",
            model="gpt-4o-mini",
            organization=tenant_setup.org_a,
            workspace=tenant_setup.ws_a,
        )
        org_b_agent = SimulatorAgent.no_workspace_objects.create(
            name="Org B Simulator",
            prompt="Be helpful in B",
            voice_provider="openai",
            voice_name="alloy",
            model="gpt-4o-mini",
            organization=tenant_setup.org_b,
            workspace=tenant_setup.ws_b,
        )

        denied_request = self._denied_request(tenant_setup)
        assert list(simulator_agent_queryset(denied_request)) == []

        serializer = SimulatorAgentSerializer(
            data={
                "name": "Blocked Simulator",
                "prompt": "Should not save",
                "voice_provider": "openai",
                "voice_name": "alloy",
                "model": "gpt-4o-mini",
            },
            context={"request": denied_request},
        )
        assert serializer.is_valid(), serializer.errors
        with pytest.raises(drf_serializers.ValidationError):
            serializer.save()
        assert not SimulatorAgent.no_workspace_objects.filter(
            name="Blocked Simulator"
        ).exists()

        allowed_request = self._allowed_request(tenant_setup)
        allowed_ids = _ids(simulator_agent_queryset(allowed_request))
        assert allowed_ids == {org_b_agent.id}
        assert org_a_agent.id not in allowed_ids

        allowed_serializer = SimulatorAgentSerializer(
            data={
                "name": "Allowed Org B Simulator",
                "prompt": "Saved in Org B",
                "voice_provider": "openai",
                "voice_name": "alloy",
                "model": "gpt-4o-mini",
            },
            context={"request": allowed_request},
        )
        assert allowed_serializer.is_valid(), allowed_serializer.errors
        created = allowed_serializer.save()
        assert created.organization_id == tenant_setup.org_b.id
        assert created.workspace_id == tenant_setup.ws_b.id

    def test_agent_prompt_optimiser_serializer_and_viewset_fail_closed(
        self, tenant_setup
    ):
        agent_optimiser = AgentOptimiser.no_workspace_objects.create(
            name="Org A Optimiser",
            configuration={"mode": "unit"},
        )
        agent_optimiser_run = AgentOptimiserRun.no_workspace_objects.create(
            agent_optimiser=agent_optimiser,
            status=AgentOptimiserRun.OptimiserStatus.COMPLETED,
            input_data={"prompt": "old"},
            result={"prompt": "new"},
            metadata={},
        )
        run_test = RunTest.no_workspace_objects.create(
            name="Org A RunTest",
            organization=tenant_setup.org_a,
            workspace=tenant_setup.ws_a,
        )
        test_execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            total_calls=1,
            completed_calls=1,
            agent_optimiser=agent_optimiser,
        )
        org_a_run = AgentPromptOptimiserRun.no_workspace_objects.create(
            name="Org A Prompt Optimiser",
            agent_optimiser=agent_optimiser,
            agent_optimiser_run=agent_optimiser_run,
            test_execution=test_execution,
            optimiser_type=AgentPromptOptimiserRun.OptimiserType.PROTEGI,
            model="gpt-4o-mini",
            status=AgentPromptOptimiserRun.Status.COMPLETED,
            result={},
            configuration={},
        )
        run_test_b = RunTest.no_workspace_objects.create(
            name="Org B RunTest",
            organization=tenant_setup.org_b,
            workspace=tenant_setup.ws_b,
        )
        test_execution_b = TestExecution.no_workspace_objects.create(
            run_test=run_test_b,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            total_calls=1,
            completed_calls=1,
            agent_optimiser=agent_optimiser,
        )
        org_b_run = AgentPromptOptimiserRun.no_workspace_objects.create(
            name="Org B Prompt Optimiser",
            agent_optimiser=agent_optimiser,
            agent_optimiser_run=agent_optimiser_run,
            test_execution=test_execution_b,
            optimiser_type=AgentPromptOptimiserRun.OptimiserType.PROTEGI,
            model="gpt-4o-mini",
            status=AgentPromptOptimiserRun.Status.COMPLETED,
            result={},
            configuration={},
        )

        denied_request = self._denied_request(tenant_setup)
        ctx = {"request": denied_request}
        serializer = AgentPromptOptimiserRunCreateSerializer(context=ctx)
        assert list(serializer._test_execution_queryset()) == []

        view = AgentPromptOptimiserRunViewSet()
        view.action = "retrieve"
        view.request = denied_request
        assert list(view.get_queryset()) == []

        allowed_request = self._allowed_request(tenant_setup)
        allowed_serializer = AgentPromptOptimiserRunCreateSerializer(
            context={"request": allowed_request}
        )
        assert _ids(allowed_serializer._test_execution_queryset()) == {
            test_execution_b.id
        }

        view.request = allowed_request
        allowed_run_ids = _ids(view.get_queryset())
        assert allowed_run_ids == {org_b_run.id}
        assert org_a_run.id not in allowed_run_ids
