"""Search never offers a quick test's hidden host as an experiment."""

import pytest

from ai_tools.tools.context.search import SearchTool
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable


@pytest.mark.django_db
def test_search_leaves_out_quick_test_hosts(tool_context, user, workspace):
    dataset = Dataset.no_workspace_objects.create(
        name="Searched",
        organization=user.organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    ExperimentsTable.no_workspace_objects.create(
        dataset=dataset,
        user=user,
        name="Quick test 1a2b",
        run_metadata={"kind": "quick_test"},
    )
    shown = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Quick wins"
    )
    result = SearchTool().run(
        {"query": "Quick", "entity_types": ["experiments"]}, tool_context
    )
    assert result.data["results"]["experiments"] == [
        {"id": str(shown.pk), "name": "Quick wins"}
    ]
