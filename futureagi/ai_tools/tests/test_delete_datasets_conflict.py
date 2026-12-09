"""Generated AI tools surface HTTP 409 refusals as CONFLICT, not INTERNAL_ERROR."""

import uuid

import pytest
from mcp_server.api_executor import APIExecutionError
from mcp_server.generated_registry import registry as generated_registry
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable

from ai_tools import error_codes
from ai_tools.generated import GeneratedAPITool
from ai_tools.registry import registry
from ai_tools.tests.fixtures import make_dataset

pytestmark = pytest.mark.django_db


def test_http_409_maps_to_conflict_tool_error(tool_context):
    class ConflictExecutor:
        def execute_sync(self, tool, arguments, context):
            raise APIExecutionError(
                "This dataset is used by 1 experiment.",
                status_code=409,
                data={"code": "dataset_in_use"},
            )

    generated = generated_registry.get("delete_datasets")
    tool = GeneratedAPITool(generated, ConflictExecutor())

    result = tool.run({"dataset_ids": [str(uuid.uuid4())]}, tool_context)

    assert result.is_error
    assert result.error_code == error_codes.CONFLICT
    assert result.data == {"code": "dataset_in_use"}


def test_delete_datasets_tool_refuses_dataset_used_by_experiments(tool_context):
    dataset = make_dataset(tool_context, name="Tool Guard Dataset")
    exp_a = ExperimentsTable.no_workspace_objects.create(
        name="Tool Guard Experiment A",
        dataset=dataset,
        user=tool_context.user,
    )
    exp_b = ExperimentsTable.no_workspace_objects.create(
        name="Tool Guard Experiment B",
        dataset=dataset,
        user=tool_context.user,
    )

    result = registry.get("delete_datasets").run(
        {"dataset_ids": [str(dataset.id)]}, tool_context
    )

    assert result.is_error
    assert result.error_code == error_codes.CONFLICT
    assert "2 experiments" in result.content
    assert result.data["code"] == "dataset_in_use"
    assert result.data["details"] == {"experiment_count": ["2"]}
    assert Dataset.all_objects.get(pk=dataset.pk).deleted is False
    assert ExperimentsTable.all_objects.get(pk=exp_a.pk).deleted is False
    assert ExperimentsTable.all_objects.get(pk=exp_b.pk).deleted is False
