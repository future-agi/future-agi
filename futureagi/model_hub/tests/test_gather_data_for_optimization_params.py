from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from model_hub.models.ai_model import AIModel
from model_hub.models.metric import Metric
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.tasks import prompt_template_optimizer

pytestmark = pytest.mark.django_db

QUOTED_VERSION = "v1' OR 1=1 OR ModelVersion = '"
SECOND_VERSION = "2.0\\') UNION SELECT 1 --"
START_DATE = "2026-03-04"
END_DATE = "2026-03-18"


def _make_optimization(organization, workspace, datasets):
    model = AIModel.all_objects.create(
        user_model_id="gather optimization params model",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=organization,
        workspace=workspace,
    )
    metric = Metric.objects.create(
        name="Stepwise metric",
        text_prompt="Score the response quality.",
        criteria_breakdown=["Score the response quality."],
        model=model,
        metric_type=Metric.MetricTypes.STEPWISE_MODEL_INFERENCE,
        evaluation_type=Metric.EvalMetricTypes.EVAL_OUTPUT,
        datasets=datasets,
    )
    optimization = OptimizeDataset.objects.create(
        name="Template optimization",
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        status=OptimizeDataset.StatusType.COMPLETED,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version="1.0",
        start_date=datetime(2026, 3, 4, 12, 0, tzinfo=UTC),
        end_date=datetime(2026, 3, 18, 12, 0, tzinfo=UTC),
        organization=organization,
        workspace=workspace,
        model=model,
        optimized_k_prompts=["Answer concisely."],
    )
    optimization.metrics.add(metric)
    return optimization, metric


def _run_gather():
    with (
        patch.object(
            prompt_template_optimizer, "ClickHouseClientSingleton"
        ) as mock_client_cls,
        patch.object(
            prompt_template_optimizer, "evaluate_top_k_prompts_cel"
        ) as mock_evaluate,
        patch.object(prompt_template_optimizer, "update_eval_record") as mock_update,
    ):
        client = mock_client_cls.return_value
        client.execute_read.return_value = []
        prompt_template_optimizer.gather_data_for_optimization._original_func()
    return client, mock_evaluate, mock_update


def test_gather_binds_dataset_values_and_scopes_to_org(user, workspace):
    optimization, metric = _make_optimization(
        user.organization,
        workspace,
        [
            {"environment": "Production", "model_version": QUOTED_VERSION},
            {"environment": "Training", "model_version": SECOND_VERSION},
        ],
    )

    client, mock_evaluate, mock_update = _run_gather()

    client.execute_read.assert_called_once()
    args = client.execute_read.call_args.args
    assert len(args) == 2
    query, params = args

    # The SQL text carries placeholders only.
    assert QUOTED_VERSION not in query
    assert SECOND_VERSION not in query
    assert str(metric.model.id) not in query
    assert str(metric.id) not in query
    assert str(optimization.id) not in query
    assert str(user.organization.id) not in query
    assert START_DATE not in query
    assert END_DATE not in query
    assert "AIModel = %(model_id)s" in query
    assert "OrgID = %(org_id)s" in query
    assert "Environment = %(env_0)s" in query
    assert "ModelVersion = %(version_0)s" in query
    assert "Environment = %(env_1)s" in query
    assert "ModelVersion = %(version_1)s" in query
    assert "EventDate >= %(start_date)s" in query
    assert "EventDate <= %(end_date)s" in query
    assert "has(EvalResults.Key, %(status_key)s)" in query
    assert "indexOf(EvalResults.Key, %(status_key)s)" in query

    assert params["org_id"] == str(metric.model.organization_id)
    assert params["org_id"] == str(user.organization.id)
    assert params["model_id"] == str(metric.model.id)
    assert params["status_key"] == f"optimized_{optimization.id}_{metric.id}_status"
    assert params["start_date"] == START_DATE
    assert params["end_date"] == END_DATE
    assert params["env_0"] == AIModel.EnvTypes.get_env_num_types("Production")
    assert params["version_0"] == QUOTED_VERSION
    assert params["env_1"] == AIModel.EnvTypes.get_env_num_types("Training")
    assert params["version_1"] == SECOND_VERSION

    mock_update.assert_not_called()
    mock_evaluate.apply_async.assert_not_called()


def test_gather_skips_metric_with_empty_datasets(user, workspace):
    _make_optimization(user.organization, workspace, [])

    client, mock_evaluate, mock_update = _run_gather()

    client.execute_read.assert_not_called()
    mock_update.assert_not_called()
    mock_evaluate.apply_async.assert_not_called()


def test_gather_skips_legacy_non_object_dataset_entries(user, workspace):
    _, metric = _make_optimization(
        user.organization,
        workspace,
        [
            "Production:v1",
            {"environment": "Validation", "model_version": "v3"},
        ],
    )

    client, _, _ = _run_gather()

    client.execute_read.assert_called_once()
    query, params = client.execute_read.call_args.args
    assert "%(env_0)s" not in query
    assert "env_0" not in params
    assert "Environment = %(env_1)s" in query
    assert params["env_1"] == AIModel.EnvTypes.get_env_num_types("Validation")
    assert params["version_1"] == "v3"
    assert params["org_id"] == str(metric.model.organization_id)


def test_gather_skips_metric_with_only_non_object_dataset_entries(user, workspace):
    _make_optimization(user.organization, workspace, ["Production:v1"])

    client, mock_evaluate, _ = _run_gather()

    client.execute_read.assert_not_called()
    mock_evaluate.apply_async.assert_not_called()
