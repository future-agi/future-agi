import asyncio
from collections.abc import Callable, Iterator
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from rest_framework import status
from temporalio.exceptions import ApplicationError

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.dataset_optimization_step import DatasetOptimizationStep
from model_hub.models.dataset_optimization_trial import DatasetOptimizationTrial
from model_hub.models.dataset_optimization_trial_item import (
    DatasetOptimizationItemEvaluation,
    DatasetOptimizationTrialItem,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.serializers.dataset_optimization import (
    DatasetOptimizationCreateSerializer,
    DatasetOptimizationListSerializer,
)
from tfc.capabilities.tests.optimization_fixtures import (
    optimization_license as optimization_license,
)
from tfc.tests.published_contract import assert_documented


@pytest.fixture
def organization(db):
    return Organization.objects.create(name="Dataset Optimization Org")


@pytest.fixture
def user(db, organization):
    return User.objects.create_user(
        email="dataset-opt@example.com",
        password="testpassword123",
        name="Dataset Opt User",
        organization=organization,
    )


@pytest.fixture
def workspace(db, organization, user):
    return Workspace.objects.create(
        name="Default Workspace",
        organization=organization,
        is_default=True,
        created_by=user,
    )


@pytest.fixture
def auth_client(
    user: User, workspace: Workspace, optimization_license: Callable[[bool], None]
) -> Iterator[Any]:
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    yield client
    client.stop_workspace_injection()


@pytest.fixture
def dataset(db, organization, workspace):
    return Dataset.objects.create(
        name="Dataset Optimization Dataset",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def output_column(db, dataset):
    return Column.objects.create(
        name="Prompt Output",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )


@pytest.fixture
def ai_model(db, organization, workspace):
    return AIModel.objects.create(
        user_model_id="gpt-4o-mini",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def eval_template(db, organization, workspace):
    return EvalTemplate.objects.create(
        name="dataset-optimization-eval-template",
        organization=organization,
        workspace=workspace,
        criteria="Evaluate {{output}}",
        model="gpt-4o-mini",
    )


@pytest.fixture
def user_eval_metric(db, organization, workspace, dataset, eval_template):
    return UserEvalMetric.no_workspace_objects.create(
        name="Dataset Optimization Metric",
        organization=organization,
        workspace=workspace,
        template=eval_template,
        dataset=dataset,
        config={"mapping": {"output": "output"}},
    )


def create_optimization_run(column, **overrides):
    data = {
        "name": "Optimization Run",
        "column": column,
        "optimizer_algorithm": OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH,
        "optimizer_config": {"num_variations": 1},
        "status": OptimizeDataset.StatusType.PENDING,
        "optimize_type": OptimizeDataset.OptimizeType.TEMPLATE,
        "environment": OptimizeDataset.EnvTypes.TRAINING,
        "version": "1.0",
    }
    data.update(overrides)
    return OptimizeDataset.objects.create(**data)


@pytest.mark.django_db
def test_dataset_optimization_create_uses_ai_model_user_model_id(
    organization, workspace, user, output_column, ai_model
):
    request = SimpleNamespace(organization=organization, workspace=workspace, user=user)
    serializer = DatasetOptimizationCreateSerializer(
        data={
            "name": "Optimization Run",
            "column_id": str(output_column.id),
            "optimizer_algorithm": OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH,
            "optimizer_model_id": "gpt-4o-mini",
            "optimizer_config": {"num_variations": 1},
            "user_eval_template_ids": [],
        },
        context={"request": request},
    )

    assert serializer.is_valid(), serializer.errors
    run = serializer.save()

    assert run.optimizer_model == ai_model
    assert run.optimizer_config["model_name"] == "gpt-4o-mini"


@pytest.mark.django_db
def test_dataset_optimization_list_returns_user_model_id(output_column, ai_model):
    run = OptimizeDataset.objects.create(
        name="Optimization Run",
        column=output_column,
        optimizer_model=ai_model,
        optimizer_algorithm=OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH,
        optimizer_config={"num_variations": 1},
        status=OptimizeDataset.StatusType.PENDING,
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version="1.0",
    )

    data = DatasetOptimizationListSerializer(run).data

    assert data["optimizer_model_id"] == "gpt-4o-mini"


@pytest.mark.django_db
class TestDatasetOptimizationWorkspaceIsolation:
    def test_list_and_actions_reject_other_workspace_runs(
        self, auth_client, organization, user, workspace, output_column
    ):
        visible_run = create_optimization_run(output_column, name="Visible run")
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            created_by=user,
        )
        other_dataset = Dataset.objects.create(
            name="Other Workspace Dataset",
            organization=organization,
            workspace=other_workspace,
        )
        other_column = Column.objects.create(
            name="Other Output",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
        )
        other_run = create_optimization_run(
            other_column,
            name="Other workspace run",
        )
        other_trial = DatasetOptimizationTrial.objects.create(
            optimization_run=other_run,
            trial_number=1,
            average_score=0.5,
            prompt="Other prompt",
        )

        list_response = auth_client.get("/model-hub/dataset-optimization/")

        assert list_response.status_code == status.HTTP_200_OK
        ids = {
            row["id"]
            for row in list_response.json()["result"]["table"]
            if row.get("id")
        }
        assert str(visible_run.id) in ids
        assert str(other_run.id) not in ids

        guarded_paths = [
            ("get", f"/model-hub/dataset-optimization/{other_run.id}/"),
            ("get", f"/model-hub/dataset-optimization/{other_run.id}/steps/"),
            ("get", f"/model-hub/dataset-optimization/{other_run.id}/graph/"),
            (
                "get",
                f"/model-hub/dataset-optimization/{other_run.id}/trial/{other_trial.id}/",
            ),
            (
                "get",
                f"/model-hub/dataset-optimization/{other_run.id}/trial/{other_trial.id}/prompt/",
            ),
            (
                "get",
                f"/model-hub/dataset-optimization/{other_run.id}/trial/{other_trial.id}/scenarios/",
            ),
            (
                "get",
                f"/model-hub/dataset-optimization/{other_run.id}/trial/{other_trial.id}/evaluations/",
            ),
            ("post", f"/model-hub/dataset-optimization/{other_run.id}/stop/"),
        ]
        for method, path in guarded_paths:
            response = getattr(auth_client, method)(path, {})
            assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_create_rejects_other_workspace_column(
        self, auth_client, organization, user
    ):
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            created_by=user,
        )
        other_dataset = Dataset.objects.create(
            name="Other Workspace Dataset",
            organization=organization,
            workspace=other_workspace,
        )
        other_column = Column.objects.create(
            name="Other Output",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
        )

        response = auth_client.post(
            "/model-hub/dataset-optimization/",
            {
                "name": "Blocked optimization",
                "column_id": str(other_column.id),
                "optimizer_algorithm": OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH,
                "optimizer_config": {"num_variations": 1},
                "user_eval_template_ids": [],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not OptimizeDataset.objects.filter(name="Blocked optimization").exists()

    def test_create_rejects_other_workspace_eval_metric(
        self, auth_client, organization, user, output_column
    ):
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            created_by=user,
        )
        other_dataset = Dataset.objects.create(
            name="Other Workspace Dataset",
            organization=organization,
            workspace=other_workspace,
        )
        template = EvalTemplate.objects.create(
            name="Other workspace eval template",
            organization=organization,
            workspace=other_workspace,
            criteria="Evaluate {{output}}",
            model="gpt-4o-mini",
        )
        other_metric = UserEvalMetric.no_workspace_objects.create(
            name="Other workspace metric",
            organization=organization,
            workspace=other_workspace,
            template=template,
            dataset=other_dataset,
            config={"mapping": {"output": "output"}},
        )

        response = auth_client.post(
            "/model-hub/dataset-optimization/",
            {
                "name": "Blocked metric optimization",
                "column_id": str(output_column.id),
                "optimizer_algorithm": OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH,
                "optimizer_config": {"num_variations": 1},
                "user_eval_template_ids": [str(other_metric.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not OptimizeDataset.objects.filter(
            name="Blocked metric optimization"
        ).exists()

    def test_patch_rejects_other_workspace_column(
        self, auth_client, organization, user, output_column
    ):
        run = create_optimization_run(output_column)
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            created_by=user,
        )
        other_dataset = Dataset.objects.create(
            name="Other Workspace Dataset",
            organization=organization,
            workspace=other_workspace,
        )
        other_column = Column.objects.create(
            name="Other Output",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
        )

        response = auth_client.patch(
            f"/model-hub/dataset-optimization/{run.id}/",
            {"column": str(other_column.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        run.refresh_from_db()
        assert run.column_id == output_column.id

    def test_delete_soft_deletes_child_steps_trials_items_and_evaluations(
        self, auth_client, output_column, user_eval_metric
    ):
        run = create_optimization_run(output_column)
        step = DatasetOptimizationStep.objects.create(
            optimization_run=run,
            step_number=1,
            name="Generate candidates",
            status=DatasetOptimizationStep.Status.COMPLETED,
        )
        trial = DatasetOptimizationTrial.objects.create(
            optimization_run=run,
            trial_number=1,
            average_score=0.8,
            prompt="Optimized prompt",
        )
        item = DatasetOptimizationTrialItem.objects.create(
            trial=trial,
            row_id="row-1",
            score=0.8,
            input_text="input",
            output_text="output",
        )
        evaluation = DatasetOptimizationItemEvaluation.objects.create(
            trial_item=item,
            eval_metric=user_eval_metric,
            score=0.8,
        )

        response = auth_client.delete(f"/model-hub/dataset-optimization/{run.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        for model, pk in [
            (OptimizeDataset, run.id),
            (DatasetOptimizationStep, step.id),
            (DatasetOptimizationTrial, trial.id),
            (DatasetOptimizationTrialItem, item.id),
            (DatasetOptimizationItemEvaluation, evaluation.id),
        ]:
            obj = model.all_objects.get(id=pk)
            assert obj.deleted is True
            assert obj.deleted_at is not None


EXPECTED_RETRIEVE_KEYS = {
    "optimiser_name",
    "optimiser_type",
    "model",
    "model_deprecated",
    "provider_logo",
    "configuration",
    "status",
    "error_message",
    "start_time",
    "parameters",
    "column_id",
    "column_name",
    "best_score",
    "baseline_score",
    "table",
    "column_config",
    "optimizer_model_id",
    "user_eval_templates",
}


@pytest.mark.django_db
def test_retrieve_returns_documented_shape(
    auth_client, output_column, ai_model, user_eval_metric
):
    run = create_optimization_run(
        output_column,
        optimizer_model=ai_model,
        best_score=0.87,
        baseline_score=0.5,
    )
    run.user_eval_template_ids.set([user_eval_metric])

    response = auth_client.get(f"/model-hub/dataset-optimization/{run.id}/")

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]

    assert set(result.keys()) == EXPECTED_RETRIEVE_KEYS

    assert result["optimiser_name"] == "Optimization Run"
    assert result["optimiser_type"] == OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH
    assert result["model"] == "gpt-4o-mini"
    assert result["optimizer_model_id"] == "gpt-4o-mini"
    assert result["column_id"] == str(output_column.id)
    assert result["column_name"] == output_column.name
    assert result["best_score"] == 0.87
    assert result["baseline_score"] == 0.5
    assert result["status"] == OptimizeDataset.StatusType.PENDING
    assert result["configuration"] == {"num_variations": 1}

    assert isinstance(result["table"], list)
    assert isinstance(result["column_config"], list)
    assert isinstance(result["parameters"], list)
    assert isinstance(result["user_eval_templates"], list)

    assert len(result["user_eval_templates"]) == 1
    eval_row = result["user_eval_templates"][0]
    assert eval_row["id"] == str(user_eval_metric.id)
    assert eval_row["eval_id"] == str(user_eval_metric.id)
    assert eval_row["template_id"] == str(user_eval_metric.template.id)

    params_by_key = {p["key"]: p for p in result["parameters"]}
    assert "num_variations" in params_by_key
    assert params_by_key["num_variations"]["label"] == "Number of Variations"
    assert params_by_key["num_variations"]["value"] == 1
    assert "model_name" not in params_by_key


@pytest.mark.django_db
def test_retrieve_falls_back_to_config_model_name(auth_client, output_column):
    run = create_optimization_run(
        output_column,
        optimizer_config={"num_variations": 1, "model_name": "gpt-4o"},
    )

    response = auth_client.get(f"/model-hub/dataset-optimization/{run.id}/")

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["model"] == "gpt-4o"
    assert result["optimizer_model_id"] == "gpt-4o"
    assert result["provider_logo"] is None or isinstance(result["provider_logo"], str)


@pytest.mark.django_db
def test_retrieve_handles_run_without_model_or_evals(auth_client, output_column):
    run = create_optimization_run(output_column)

    response = auth_client.get(f"/model-hub/dataset-optimization/{run.id}/")

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["model"] is None
    assert result["optimizer_model_id"] is None
    assert result["provider_logo"] is None
    assert result["user_eval_templates"] == []
    assert result["table"] == []


@pytest.mark.django_db
def test_retrieve_table_row_shape_for_trial_without_baseline(
    auth_client, output_column, ai_model, user_eval_metric
):
    """Regression: non-baseline trial with no baseline present must serialize
    with score_percentage_change=None and eval_scores as a keyed mapping.
    """
    run = create_optimization_run(
        output_column,
        optimizer_model=ai_model,
    )
    run.user_eval_template_ids.set([user_eval_metric])
    trial = DatasetOptimizationTrial.objects.create(
        optimization_run=run,
        trial_number=1,
        is_baseline=False,
        prompt="candidate prompt",
        average_score=0.75,
    )
    item = DatasetOptimizationTrialItem.objects.create(
        trial=trial,
        row_id="row-1",
        score=0.75,
        reason="",
    )
    DatasetOptimizationItemEvaluation.objects.create(
        trial_item=item,
        eval_metric=user_eval_metric,
        score=0.75,
        reason="",
    )

    response = auth_client.get(f"/model-hub/dataset-optimization/{run.id}/")
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert len(result["table"]) == 1
    row = result["table"][0]
    assert row["score_percentage_change"] is None
    assert row["is_best"] is True
    assert isinstance(row["eval_scores"], dict)
    metric_id = str(user_eval_metric.id)
    assert metric_id in row["eval_scores"]
    assert row["eval_scores"][metric_id]["score"] == 0.75
    assert row["eval_scores"][metric_id]["percentage_change"] is None


# ==================== Serializer: _prepare_dataset_execution_data ====================
#
# The dataset-optimization Temporal serializer feeds an execution_data dict
# to the downstream shell EvalTemplate reconstructor. These tests drive the
# serializer end to end with real DB rows and assert the five columnar keys
# it must now emit for each eval template output type. Without these keys
# the downstream shell's ``output_type_normalized`` is ``None`` and the
# scorer falls back to ``percentage`` for every row.


def _make_template(
    organization,
    workspace,
    name,
    output_type_normalized,
    choice_scores=None,
    pass_threshold=0.5,
):
    return EvalTemplate.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        criteria="Evaluate {{output}}",
        model="gpt-4o-mini",
        output_type_normalized=output_type_normalized,
        choice_scores=choice_scores,
        pass_threshold=pass_threshold,
        config={
            "output": "choices"
            if output_type_normalized != "pass_fail"
            else "Pass/Fail",
            "required_keys": ["output"],
            "eval_type_id": "AgentEvaluator",
        },
    )


def _make_user_eval_metric(organization, workspace, dataset, template):
    return UserEvalMetric.no_workspace_objects.create(
        name=f"{template.name}_metric",
        organization=organization,
        workspace=workspace,
        template=template,
        dataset=dataset,
        config={"mapping": {"output": "output"}, "config": {}},
        model="gpt-4o-mini",
    )


@pytest.mark.django_db
def test_serializer_emits_scoring_fields_for_pass_fail_template(
    organization, workspace, dataset, output_column
):
    from tfc.temporal.dataset_optimization.activities import (
        _prepare_dataset_execution_data,
    )

    template = _make_template(
        organization,
        workspace,
        "esc_pass_fail_tpl",
        "pass_fail",
        choice_scores=None,
        pass_threshold=0.7,
    )
    uem = _make_user_eval_metric(organization, workspace, dataset, template)

    result = _prepare_dataset_execution_data(
        output_column, dataset, [uem], initial_prompt="hello {{Prompt Output}}"
    )
    # No dataset rows so no call_executions, but eval_configs is populated
    # only when at least one row exists; we check the emitted call_executions
    # after adding a row below.

    from model_hub.models.develop_dataset import Cell, Row

    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=output_column, row=row, value="Passed")

    result = _prepare_dataset_execution_data(
        output_column, dataset, [uem], initial_prompt="hello {{Prompt Output}}"
    )
    assert len(result["call_executions"]) == 1
    evals = result["call_executions"][0]["evaluations"]
    assert len(evals) == 1
    ev = evals[0]
    assert ev["output_type_normalized"] == "pass_fail"
    assert ev["choice_scores"] is None
    assert ev["pass_threshold"] == 0.7
    assert ev["eval_config_id"] == str(uem.id)
    assert ev["eval_name"] == uem.name


@pytest.mark.django_db
def test_serializer_emits_scoring_fields_for_deterministic_with_choice_scores(
    organization, workspace, dataset, output_column
):
    from model_hub.models.develop_dataset import Cell, Row
    from tfc.temporal.dataset_optimization.activities import (
        _prepare_dataset_execution_data,
    )

    template = _make_template(
        organization,
        workspace,
        "det_choice_tpl",
        "deterministic",
        choice_scores={"Good": 1.0, "Neutral": 0.5, "Bad": 0.0},
    )
    uem = _make_user_eval_metric(organization, workspace, dataset, template)
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=output_column, row=row, value="Good")

    result = _prepare_dataset_execution_data(
        output_column, dataset, [uem], initial_prompt="hello {{Prompt Output}}"
    )
    ev = result["call_executions"][0]["evaluations"][0]
    assert ev["output_type_normalized"] == "deterministic"
    assert ev["choice_scores"] == {"Good": 1.0, "Neutral": 0.5, "Bad": 0.0}


@pytest.mark.django_db
def test_serializer_emits_scoring_fields_for_percentage_no_choice_scores(
    organization, workspace, dataset, output_column
):
    from model_hub.models.develop_dataset import Cell, Row
    from tfc.temporal.dataset_optimization.activities import (
        _prepare_dataset_execution_data,
    )

    template = _make_template(
        organization,
        workspace,
        "pct_tpl",
        "percentage",
    )
    uem = _make_user_eval_metric(organization, workspace, dataset, template)
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=output_column, row=row, value="0.75")

    result = _prepare_dataset_execution_data(
        output_column, dataset, [uem], initial_prompt="hello {{Prompt Output}}"
    )
    ev = result["call_executions"][0]["evaluations"][0]
    assert ev["output_type_normalized"] == "percentage"
    assert ev["choice_scores"] is None


@pytest.mark.django_db
def test_serializer_preserves_pre_existing_keys(
    organization, workspace, dataset, output_column
):
    from model_hub.models.develop_dataset import Cell, Row
    from tfc.temporal.dataset_optimization.activities import (
        _prepare_dataset_execution_data,
    )

    template = _make_template(
        organization,
        workspace,
        "pre_existing_keys_tpl",
        "deterministic",
    )
    uem = _make_user_eval_metric(organization, workspace, dataset, template)
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=output_column, row=row, value="X")

    result = _prepare_dataset_execution_data(
        output_column, dataset, [uem], initial_prompt="hello {{Prompt Output}}"
    )
    ev = result["call_executions"][0]["evaluations"][0]
    for key in (
        "eval_template_id",
        "eval_template_name",
        "description",
        "criteria",
        "template_config",
        "config",
        "mapping",
        "model",
        "eval_type_id",
        "output_type",
        "required_keys",
    ):
        assert key in ev, f"pre-existing key {key!r} dropped"


# ==================== /stop/ endpoint: select_for_update(of=("self",)) ====================
#
# Regression: before scoping the lock to the target table, the queryset
# raised ``FOR UPDATE cannot be applied to the nullable side of an outer
# join`` because ``get_queryset`` on the viewset joins across a nullable
# workspace FK. These tests drive the endpoint end to end and assert that
# a run in ``running`` status transitions to ``cancelled`` on POST /stop/.


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("body", [None, {"name": "x"}])
def test_stop_endpoint_transitions_running_run_via_scoped_lock(
    auth_client, output_column, user_eval_metric, body
):
    """Regression: before ``select_for_update(of=("self",))`` this endpoint
    raised ``FOR UPDATE cannot be applied to the nullable side of an outer
    join`` (Postgres) and returned 400 with a generic error. The workspace
    fixture used here is the default one, which exercises the outer-join
    branch of ``_request_workspace_filter``. Scoping the lock to the target
    table lets the same request return 200 and transition the run to
    ``cancelled``.
    """
    run = create_optimization_run(
        output_column,
        status=OptimizeDataset.StatusType.RUNNING,
    )
    run.user_eval_template_ids.add(user_eval_metric)

    with patch(
        "model_hub.views.dataset_optimization.cancel_dataset_optimization",
        return_value=True,
    ):
        response = auth_client.post(
            f"/model-hub/dataset-optimization/{run.id}/stop/", body, format="json"
        )
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["success"] is True
    assert_documented("post", "/model-hub/dataset-optimization/{id}/stop/", response)
    run.refresh_from_db()
    assert run.status == OptimizeDataset.StatusType.CANCELLED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "body,content_type",
    [
        ("{not json", "application/json"),
        ('{"name": "x"}', "application/x-www-form-urlencoded"),
        ("stop", "text/plain"),
    ],
)
def test_a_body_that_cannot_be_read_still_stops_the_run(
    auth_client, output_column, user_eval_metric, body, content_type
):
    run = create_optimization_run(
        output_column,
        status=OptimizeDataset.StatusType.RUNNING,
    )
    run.user_eval_template_ids.add(user_eval_metric)

    with patch(
        "model_hub.views.dataset_optimization.cancel_dataset_optimization",
        return_value=True,
    ):
        response = auth_client.post(
            f"/model-hub/dataset-optimization/{run.id}/stop/",
            body,
            content_type=content_type,
        )
    assert response.status_code == status.HTTP_200_OK
    run.refresh_from_db()
    assert run.status == OptimizeDataset.StatusType.CANCELLED


# ==================== create: deprecated model guard ====================
#
# Regression: the guard used to read ``optimizer_config.model_name``, but the
# endpoint receives the model as top-level ``optimizer_model_id`` (the FE
# drawer strips ``model_name`` from ``optimizer_config``), so it never fired.
# ``text-embedding-3-large`` is in AVAILABLE_MODELS but stripped by the
# runtime deny-list, so it must be rejected.


@pytest.mark.django_db
class TestCreateDeprecatedModelGuard:
    def _payload(self, column, **overrides):
        payload = {
            "name": "Deprecated model optimization",
            "column_id": str(column.id),
            "optimizer_algorithm": OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH,
            "optimizer_config": {"num_variations": 1},
            "user_eval_template_ids": [],
        }
        payload.update(overrides)
        return payload

    def test_create_rejects_deprecated_top_level_optimizer_model_id(
        self, auth_client, output_column
    ):
        response = auth_client.post(
            "/model-hub/dataset-optimization/",
            self._payload(output_column, optimizer_model_id="text-embedding-3-large"),
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "no longer available" in str(response.json())
        assert not OptimizeDataset.objects.filter(
            name="Deprecated model optimization"
        ).exists()

    def test_create_rejects_deprecated_model_in_optimizer_config(
        self, auth_client, output_column
    ):
        response = auth_client.post(
            "/model-hub/dataset-optimization/",
            self._payload(
                output_column,
                optimizer_config={
                    "num_variations": 1,
                    "model_name": "text-embedding-3-large",
                },
            ),
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "no longer available" in str(response.json())

    @pytest.mark.parametrize("rerun", [False, True])
    def test_license_required_to_run_but_history_stays_readable(
        self,
        auth_client: Any,
        output_column: Column,
        ai_model: AIModel,
        user_eval_metric: UserEvalMetric,
        optimization_license: Callable[[bool], None],
        rerun: bool,
        django_capture_on_commit_callbacks: Callable[..., Any],
    ) -> None:
        path = "/model-hub/dataset-optimization/"
        run = create_optimization_run(output_column, optimizer_model=ai_model)
        optimization_license(False)
        listing = auth_client.get(path)
        assert listing.status_code == 200
        assert str(run.id) in {row["id"] for row in listing.json()["result"]["table"]}
        detail = auth_client.get(f"{path}{run.id}/")
        assert detail.status_code == 200
        assert detail.json()["result"]["optimiser_name"] == run.name

        # The rerun drawer resubmits the old configuration as a new run.
        payload = self._payload(
            output_column,
            name="Rerun" if rerun else "New run",
            optimizer_model_id="gpt-4o-mini",
            optimizer_config=run.optimizer_config if rerun else {"num_variations": 2},
            user_eval_template_ids=[str(user_eval_metric.id)],
        )
        with patch(
            "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow"
        ) as start:
            with django_capture_on_commit_callbacks(execute=True):
                response = auth_client.post(path, payload, format="json")
            assert response.status_code == 402
            assert response.json()["error"]["code"] == "LICENSE_MISSING"
            start.assert_not_called()
            assert not OptimizeDataset.objects.filter(name=payload["name"]).exists()

            optimization_license(True)
            with django_capture_on_commit_callbacks(execute=True):
                response = auth_client.post(path, payload, format="json")
            assert response.status_code == 201
            start.assert_called_once()

    def test_create_allows_available_model(
        self, auth_client, output_column, ai_model, user_eval_metric
    ):
        with patch(
            "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow",
            return_value=None,
        ):
            response = auth_client.post(
                "/model-hub/dataset-optimization/",
                self._payload(
                    output_column,
                    optimizer_model_id="gpt-4o-mini",
                    user_eval_template_ids=[str(user_eval_metric.id)],
                ),
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert OptimizeDataset.objects.filter(
            name="Deprecated model optimization"
        ).exists()


@pytest.mark.django_db
def test_list_serializer_marks_deprecated_model(output_column):
    run = create_optimization_run(
        output_column,
        optimizer_config={
            "num_variations": 1,
            "model_name": "text-embedding-3-large",
        },
    )

    data = DatasetOptimizationListSerializer(run).data

    assert data["model_deprecated"] is True


@pytest.mark.django_db
def test_list_serializer_marks_available_model(output_column, ai_model):
    run = create_optimization_run(output_column, optimizer_model=ai_model)

    data = DatasetOptimizationListSerializer(run).data

    assert data["model_deprecated"] is False


def test_list_pagination_caps_limit_param():
    from rest_framework.request import Request
    from rest_framework.test import APIRequestFactory

    from model_hub.views.dataset_optimization import DatasetOptimizationPagination

    paginator = DatasetOptimizationPagination()
    request = Request(APIRequestFactory().get("/", {"limit": "100000"}))

    assert paginator.get_page_size(request) == 100


@pytest.mark.django_db
def test_optimization_list_keeps_accepting_large_limits(auth_client, output_column):
    """Documenting the list query must not 400 limit=200; the paginator already
    silently caps at 100."""
    run = create_optimization_run(output_column, name="large-limit-run")

    response = auth_client.get("/model-hub/dataset-optimization/", {"limit": 200})

    assert response.status_code == status.HTTP_200_OK, response.content
    ids = {row["id"] for row in response.json()["result"]["table"] if row.get("id")}
    assert str(run.id) in ids


# ==================== limits on numeric optimizer settings ====================

HUGE = 10**15

VALID_OPTIMIZER_CONFIGS = {
    "random_search": {"num_variations": 3},
    "protegi": {
        "beam_size": 4,
        "num_gradients": 4,
        "errors_per_gradient": 4,
        "prompts_per_gradient": 1,
        "num_rounds": 3,
    },
    "bayesian": {"min_examples": 2, "max_examples": 4, "n_trials": 5},
    "metaprompt": {"task_description": "Shorter answers", "num_rounds": 4},
    "promptwizard": {"mutate_rounds": 3, "refine_iterations": 2, "beam_size": 2},
    "gepa": {"max_metric_calls": 40},
}

NUMERIC_SETTINGS = [
    (algorithm, key)
    for algorithm, config in VALID_OPTIMIZER_CONFIGS.items()
    for key in config
    if key != "task_description"
]


@pytest.fixture
def started_workflows(monkeypatch):
    started = []
    monkeypatch.setattr(
        "tfc.temporal.dataset_optimization.client.start_dataset_optimization_workflow",
        started.append,
    )
    return started


@pytest.mark.django_db
class TestOptimizerSettingLimits:
    def _create(self, client, column, algorithm, config):
        return client.post(
            "/model-hub/dataset-optimization/",
            {
                "name": "Limited optimization",
                "column_id": str(column.id),
                "optimizer_algorithm": algorithm,
                "optimizer_config": config,
                "user_eval_template_ids": [],
            },
            format="json",
        )

    def _assert_refused(self, response, key, started):
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert f"{key} must be a whole number from 1 to" in str(response.json())
        assert not OptimizeDataset.objects.filter(name="Limited optimization").exists()
        assert started == []

    @pytest.mark.parametrize(("algorithm", "key"), NUMERIC_SETTINGS)
    def test_create_rejects_huge_value(
        self, auth_client, output_column, started_workflows, algorithm, key
    ):
        config = {**VALID_OPTIMIZER_CONFIGS[algorithm], key: HUGE}

        response = self._create(auth_client, output_column, algorithm, config)

        self._assert_refused(response, key, started_workflows)

    @pytest.mark.parametrize("value", [101, 0, -1, "3", True, 2.5, None])
    def test_create_rejects_value_outside_range(
        self, auth_client, output_column, started_workflows, value
    ):
        config = {**VALID_OPTIMIZER_CONFIGS["metaprompt"], "num_rounds": value}

        response = self._create(auth_client, output_column, "metaprompt", config)

        self._assert_refused(response, "num_rounds", started_workflows)

    def test_create_rejects_too_many_candidates_in_total(
        self, auth_client, output_column, started_workflows
    ):
        config = {
            "beam_size": 20,
            "num_gradients": 20,
            "errors_per_gradient": 4,
            "prompts_per_gradient": 20,
            "num_rounds": 100,
        }

        response = self._create(auth_client, output_column, "protegi", config)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "prompt candidates" in str(response.json())
        assert started_workflows == []

    @pytest.mark.parametrize(
        ("algorithm", "config"),
        [
            *VALID_OPTIMIZER_CONFIGS.items(),
            ("random_search", {"num_variations": 100}),
            ("gepa", {"max_metric_calls": 10_000}),
            ("protegi", {**VALID_OPTIMIZER_CONFIGS["protegi"], "num_rounds": 100}),
        ],
    )
    def test_create_accepts_values_in_range(
        self,
        auth_client,
        output_column,
        started_workflows,
        algorithm,
        config,
        django_capture_on_commit_callbacks,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = self._create(auth_client, output_column, algorithm, config)

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        run = OptimizeDataset.objects.get(name="Limited optimization")
        assert run.optimizer_config == config
        assert started_workflows == [str(run.id)]

    @pytest.mark.parametrize("value", [HUGE, 0, "3"])
    def test_patch_rejects_value_outside_range(self, auth_client, output_column, value):
        run = create_optimization_run(output_column)

        response = auth_client.patch(
            f"/model-hub/dataset-optimization/{run.id}/",
            {"optimizer_config": {"num_variations": value}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "num_variations must be a whole number" in str(response.json())
        run.refresh_from_db()
        assert run.optimizer_config == {"num_variations": 1}

    def test_patch_accepts_value_in_range_with_model_name(
        self, auth_client, output_column
    ):
        run = create_optimization_run(output_column)
        config = {"num_variations": 10, "model_name": "gpt-4o-mini"}

        response = auth_client.patch(
            f"/model-hub/dataset-optimization/{run.id}/",
            {"optimizer_config": config},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        run.refresh_from_db()
        assert run.optimizer_config == config

    @pytest.mark.parametrize(
        "sent_settings",
        [
            {},
            {"optimizer_config": {"num_variations": HUGE}},
            {"optimizer_algorithm": "random_search"},
        ],
    )
    def test_patch_rejects_unchanged_stored_settings_outside_range(
        self, auth_client, output_column, sent_settings
    ):
        run = create_optimization_run(
            output_column, optimizer_config={"num_variations": HUGE}
        )

        response = auth_client.patch(
            f"/model-hub/dataset-optimization/{run.id}/",
            {"name": "Renamed run", **sent_settings},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "num_variations must be a whole number" in str(response.json())
        run.refresh_from_db()
        assert run.name == "Optimization Run"
        assert run.optimizer_config == {"num_variations": HUGE}

    def test_patch_replaces_stored_settings_outside_range(
        self, auth_client, output_column
    ):
        run = create_optimization_run(
            output_column, optimizer_config={"num_variations": HUGE}
        )

        response = auth_client.patch(
            f"/model-hub/dataset-optimization/{run.id}/",
            {"name": "Renamed run", "optimizer_config": {"num_variations": 3}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        run.refresh_from_db()
        assert run.name == "Renamed run"
        assert run.optimizer_config == {"num_variations": 3}

    @pytest.mark.parametrize("config", [None, {}, {"num_variations": 3}])
    def test_patch_of_another_field_saves_with_stored_settings_in_range(
        self, auth_client, output_column, config
    ):
        run = create_optimization_run(output_column, optimizer_config=config)

        response = auth_client.patch(
            f"/model-hub/dataset-optimization/{run.id}/",
            {"name": "Renamed run"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        run.refresh_from_db()
        assert run.name == "Renamed run"
        assert run.optimizer_config == config


class _NoopHeartbeater:
    def __init__(self, *_args, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


@pytest.fixture
def optimization_activities(
    monkeypatch: pytest.MonkeyPatch, optimization_license: Callable[[bool], None]
) -> ModuleType:
    from tfc.temporal.dataset_optimization import activities

    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    monkeypatch.setattr(activities, "Heartbeater", _NoopHeartbeater)
    return activities


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("entry", ["setup_run_activity", "run_optimization_activity"])
def test_dataset_worker_rechecks_license(
    optimization_activities: ModuleType,
    output_column: Column,
    optimization_license: Callable[[bool], None],
    entry: str,
) -> None:
    run = create_optimization_run(output_column)
    optimization_license(False)
    with pytest.raises(ApplicationError) as caught:
        asyncio.run(getattr(optimization_activities, entry)({"run_id": str(run.id)}))
    assert caught.value.non_retryable
    assert caught.value.type == "CapabilityDenied"
    run.refresh_from_db()
    assert run.status == OptimizeDataset.StatusType.PENDING


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("entry", ["setup_run_activity", "run_optimization_activity"])
@pytest.mark.parametrize(
    ("algorithm", "key", "value"),
    [
        ("protegi", "num_rounds", HUGE),
        ("protegi", "num_rounds", 0),
        ("promptwizard", "refine_iterations", HUGE),
        ("promptwizard", "refine_iterations", -1),
    ],
)
def test_activity_fails_stored_run_outside_limits_without_retry(
    optimization_activities, output_column, entry, algorithm, key, value
):
    run = create_optimization_run(
        output_column,
        optimizer_algorithm=algorithm,
        optimizer_config={**VALID_OPTIMIZER_CONFIGS[algorithm], key: value},
    )

    with pytest.raises(ApplicationError) as caught:
        asyncio.run(getattr(optimization_activities, entry)({"run_id": str(run.id)}))

    assert caught.value.non_retryable is True
    assert caught.value.type == "InvalidOptimiserSettings"
    assert f"{key} must be a whole number" in str(caught.value)
    run.refresh_from_db()
    assert run.status == OptimizeDataset.StatusType.PENDING


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("algorithm", "expected"),
    [
        ("random_search", 3),
        ("protegi", 45),
        ("bayesian", 5),
        ("metaprompt", 4),
        ("promptwizard", 20),
        ("gepa", 40),
    ],
)
def test_setup_activity_counts_trials_for_form_defaults(
    optimization_activities, output_column, algorithm, expected
):
    run = create_optimization_run(
        output_column,
        optimizer_algorithm=algorithm,
        optimizer_config=dict(VALID_OPTIMIZER_CONFIGS[algorithm]),
    )

    setup = asyncio.run(
        optimization_activities.setup_run_activity({"run_id": str(run.id)})
    )

    assert setup["total_trials"] == expected
    run.refresh_from_db()
    assert run.status == OptimizeDataset.StatusType.RUNNING
