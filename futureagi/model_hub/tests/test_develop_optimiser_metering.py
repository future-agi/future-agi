"""Usage tracking for optimizations created without an input column."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.develop_optimisation import OptimizationDataset
from model_hub.tasks.optimisation_runner import process_optimization
from model_hub.views.develop_optimiser import DevelopOptimizer
from tfc.capabilities.tests.optimization_fixtures import (
    optimization_license as optimization_license,
)
from tfc.constants.api_calls import APICallTypeChoices


@pytest.mark.django_db
@pytest.mark.parametrize("include_null_column", [False, True])
@pytest.mark.usefixtures("optimization_license")
def test_columnless_optimization_records_usage(
    auth_client, organization, user, workspace, include_null_column
):
    dataset = Dataset.no_workspace_objects.create(
        name="Columnless Optimization Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    payload = {
        "name": "Columnless Optimization",
        "dataset_id": str(dataset.id),
        "messages": [{"role": "user", "content": [{"type": "text", "text": "Answer"}]}],
        "user_eval_template_ids": [],
        "model_config": {
            "model_name": "gpt-4o-mini",
            "temperature": 0.0,
            "max_tokens": 100,
        },
        "optimize_type": "PROMPT_TEMPLATE",
    }
    if include_null_column:
        payload["column_id"] = None

    response = auth_client.post(
        "/model-hub/optimisation/create/", payload, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    optimization = OptimizationDataset.no_workspace_objects.get(
        dataset=dataset, name=payload["name"]
    )
    assert optimization.column_id is None

    with (
        patch("model_hub.tasks.optimisation_runner.close_old_connections"),
        patch(
            "model_hub.views.develop_optimiser.log_and_deduct_cost_for_api_request"
        ) as record,
        patch(
            "model_hub.views.develop_optimiser.DevelopOptimizer.runner_topk_develop_optimizer"
        ),
        patch(
            "model_hub.views.develop_optimiser.DevelopOptimizer._update_api_call_log_row"
        ),
    ):
        process_optimization(optimization)

    record.assert_called_once_with(
        organization,
        APICallTypeChoices.DATASET_OPTIMIZATION.value,
        {
            "input_tokens": 0,
            "reference_id": str(optimization.id),
            "input": "",
        },
        source="optimisation",
        workspace=workspace,
    )


def test_optimization_eval_usage_names_evaluated_dataset():
    optimizer = DevelopOptimizer.__new__(DevelopOptimizer)
    optimizer.dataset = SimpleNamespace(id=uuid.uuid4())
    optimizer.optimize_dataset = SimpleNamespace(id=uuid.uuid4())
    eval_template = SimpleNamespace(id=uuid.uuid4())
    column = SimpleNamespace(id=uuid.uuid4())

    with (
        patch("model_hub.views.develop_optimiser.close_old_connections"),
        patch(
            "model_hub.views.develop_optimiser.optimization_metrics",
            return_value=[eval_template],
        ),
        patch("model_hub.views.develop_optimiser.EvaluationRunner") as runner_cls,
    ):
        optimizer.run_evaluation(column, column)

    assert runner_cls.call_count == 2
    for call in runner_cls.call_args_list:
        source_configs = call.kwargs["source_configs"]
        assert source_configs["dataset_id"] == str(optimizer.dataset.id)
        assert source_configs["dataset_id"] != str(optimizer.optimize_dataset.id)
        assert source_configs["optimization_id"] == str(optimizer.optimize_dataset.id)
        assert source_configs["source"] == "optimization"
