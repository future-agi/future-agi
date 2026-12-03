import uuid

import pytest

from ai_tools.base import ToolContext
from ai_tools.registry import registry


def _second_organization_workspace():
    """Create another organization with an owner, a membership and a default
    workspace, and return the organization and the workspace."""
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level

    organization = Organization.objects.create(name="Second search organization")
    owner = User.objects.create_user(
        email=f"search-owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Second search owner",
        organization=organization,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=owner, organization=organization, level=Level.OWNER, is_active=True
    )
    workspace = Workspace.objects.create(
        name="Second search workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner,
        workspace=workspace,
        level=Level.OWNER,
        is_active=True,
        organization_membership=membership,
    )
    return organization, workspace


def _experiment(organization, workspace, name):
    from model_hub.models.choices import DatasetSourceChoices
    from model_hub.models.develop_dataset import Dataset
    from model_hub.models.experiments import ExperimentsTable

    dataset = Dataset.objects.create(
        name=f"{name} dataset",
        source=DatasetSourceChoices.BUILD.value,
        organization=organization,
        workspace=workspace,
    )
    return ExperimentsTable.objects.create(name=name, dataset=dataset)


@pytest.mark.django_db
class TestSearchExperimentsScope:
    def test_search_returns_only_experiments_in_the_caller_scope(self, tool_context):
        from accounts.models.workspace import Workspace

        own = _experiment(
            tool_context.organization, tool_context.workspace, "scoped-search own"
        )
        other_organization, other_workspace = _second_organization_workspace()
        _experiment(other_organization, other_workspace, "scoped-search other org")
        team_workspace = Workspace.objects.create(
            name="Search team workspace",
            organization=tool_context.organization,
            is_default=False,
            is_active=True,
            created_by=tool_context.user,
        )
        _experiment(
            tool_context.organization, team_workspace, "scoped-search other workspace"
        )

        result = registry.get("search").run(
            {"query": "scoped-search", "entity_types": '["experiments"]'}, tool_context
        )

        assert not result.is_error, result.content
        assert result.data["results"]["experiments"] == [
            {"id": str(own.id), "name": "scoped-search own"}
        ]

    def test_search_without_organization_returns_no_experiments(self, tool_context):
        _experiment(tool_context.organization, tool_context.workspace, "orphan-search")
        context = ToolContext(user=None, organization=None, workspace=None)

        result = registry.get("search").run(
            {"query": "orphan-search", "entity_types": '["experiments"]'}, context
        )

        assert not result.is_error, result.content
        assert result.data["total"] == 0


@pytest.mark.django_db
class TestSearchTool:
    @pytest.mark.parametrize("query", ['{"status":"FAILED"}', '["ERROR"]'])
    def test_search_preserves_literal_json_query(self, tool_context, query):
        from model_hub.models.choices import DatasetSourceChoices
        from model_hub.models.develop_dataset import Dataset

        dataset = Dataset.objects.create(
            name=query,
            source=DatasetSourceChoices.BUILD.value,
            organization=tool_context.organization,
            workspace=tool_context.workspace,
        )
        result = registry.get("search").run(
            {"query": query, "entity_types": '["datasets"]'}, tool_context
        )

        assert not result.is_error, result.content
        assert result.data["query"] == query
        assert result.data["total"] == 1
        assert result.data["results"]["datasets"] == [
            {"id": str(dataset.id), "name": query}
        ]


class TestReadSchemaTool:
    def test_read_schema_evaluations(self, tool_context):
        tool = registry.get("read_schema")
        result = tool.run({"entity_type": "evaluations"}, tool_context)

        assert not result.is_error
        assert "Evaluation Schema" in result.content
        assert "status" in result.content
        assert "eval_template" in result.content

    def test_read_schema_datasets(self, tool_context):
        tool = registry.get("read_schema")
        result = tool.run({"entity_type": "datasets"}, tool_context)

        assert not result.is_error
        assert "Dataset Schema" in result.content
        assert "Column Schema" in result.content

    def test_read_schema_traces(self, tool_context):
        tool = registry.get("read_schema")
        result = tool.run({"entity_type": "traces"}, tool_context)

        assert not result.is_error
        assert "Trace Schema" in result.content
        assert "Span Schema" in result.content

    def test_read_schema_invalid_type(self, tool_context):
        tool = registry.get("read_schema")
        result = tool.run({"entity_type": "invalid"}, tool_context)

        assert result.is_error


class TestReadTaxonomyTool:
    def test_taxonomy_dataset_sources(self, tool_context):
        tool = registry.get("read_taxonomy")
        result = tool.run({"category": "dataset_sources"}, tool_context)

        assert not result.is_error
        assert "BUILD" in result.content
        assert "UPLOAD" in result.content
        assert "API" in result.content
        assert "SYNTHETIC" in result.content

    def test_taxonomy_trace_span_types(self, tool_context):
        tool = registry.get("read_taxonomy")
        result = tool.run({"category": "trace_span_types"}, tool_context)

        assert not result.is_error
        assert "llm" in result.content
        assert "tool" in result.content
        assert "agent" in result.content

    def test_taxonomy_model_types(self, tool_context):
        tool = registry.get("read_taxonomy")
        result = tool.run({"category": "model_types"}, tool_context)

        assert not result.is_error
        assert "GENERATIVE_LLM" in result.content

    def test_taxonomy_eval_types(self, tool_context):
        tool = registry.get("read_taxonomy")
        result = tool.run({"category": "eval_types"}, tool_context)

        # May have no templates in test db, but should not error
        assert not result.is_error

    def test_taxonomy_invalid_category(self, tool_context):
        tool = registry.get("read_taxonomy")
        result = tool.run({"category": "invalid"}, tool_context)

        assert result.is_error
