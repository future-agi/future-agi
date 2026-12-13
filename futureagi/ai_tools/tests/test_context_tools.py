import uuid

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ai_tools.base import ToolContext
from ai_tools.registry import registry
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import (
    make_agent_definition,
    make_dataset,
    make_eval_template,
    make_evaluation,
    make_project,
    make_prompt_template,
    make_trace,
)
from tfc.constants.roles import OrganizationRoles

SHARED_NAME = "QA baseline"
OTHER_ENTITY_TYPES = (
    "evaluations",
    "datasets",
    "agents",
    "projects",
    "prompt_templates",
)


def _context_in_new_organization(name):
    organization = Organization.objects.create(name=name)
    user = User.objects.create_user(
        email=f"search-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Second Search User",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    workspace = Workspace.objects.create(
        name=f"{name} Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return ToolContext(user=user, organization=organization, workspace=workspace)


def _context_in_private_workspace(tool_context, name):
    workspace = Workspace.objects.create(
        name=name,
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )
    return ToolContext(
        user=tool_context.user,
        organization=tool_context.organization,
        workspace=workspace,
    )


def _seed(context, label, name=SHARED_NAME):
    """Create an experiment and a trace called ``name`` owned by ``context``."""
    from model_hub.models.experiments import ExperimentsTable

    dataset = make_dataset(context, name=f"{label} dataset")
    experiment = ExperimentsTable.objects.create(
        name=name, dataset=dataset, user=context.user
    )
    project = make_project(context, name=f"{label} tracing project")
    trace = make_trace(context, project=project, name=name)
    return {
        "experiment": str(experiment.id),
        "trace": str(trace.id),
        "project": project.name,
    }


def _search(context, query=SHARED_NAME):
    return run_tool(
        "search",
        {"query": query, "entity_types": ["experiments", "traces"]},
        context,
    )


def _seed_entity(context, entity_type, name=SHARED_NAME):
    """Create one record of ``entity_type`` named ``name`` owned by ``context``."""
    if entity_type == "evaluations":
        template = make_eval_template(context, name=name)
        return make_evaluation(context, eval_template=template)
    if entity_type == "datasets":
        return make_dataset(context, name=name)
    if entity_type == "agents":
        return make_agent_definition(context, name=name)
    if entity_type == "projects":
        return make_project(context, name=name)
    if entity_type == "prompt_templates":
        return make_prompt_template(context, name=name)
    raise AssertionError(f"Unhandled entity type: {entity_type}")


def _search_entity(context, entity_type, query=SHARED_NAME):
    return run_tool(
        "search",
        {"query": query, "entity_types": [entity_type]},
        context,
    )


def _assert_sees_only(result, own, other):
    assert not result.is_error, result.content
    assert result.data["total"] == 2
    assert result.data["results"]["experiments"] == [
        {"id": own["experiment"], "name": SHARED_NAME}
    ]
    assert result.data["results"]["traces"] == [
        {"id": own["trace"], "name": SHARED_NAME}
    ]
    assert own["project"] in result.content
    for value in other.values():
        assert value not in result.content


@pytest.fixture(params=["two_organizations", "two_private_workspaces"])
def two_callers(request, tool_context):
    if request.param == "two_organizations":
        return tool_context, _context_in_new_organization("Second Search Org")
    return (
        _context_in_private_workspace(tool_context, "First Private Workspace"),
        _context_in_private_workspace(tool_context, "Second Private Workspace"),
    )


@pytest.mark.django_db
class TestSearchOwnership:
    def test_each_caller_sees_only_their_own_records(self, two_callers):
        first, second = two_callers
        first_rows = _seed(first, "First")
        second_rows = _seed(second, "Second")

        _assert_sees_only(_search(first), first_rows, second_rows)
        _assert_sees_only(_search(second), second_rows, first_rows)

    def test_query_matching_only_other_records_returns_nothing(self, two_callers):
        first, second = two_callers
        other_rows = _seed(second, "Second", name="Second only run")

        result = _search(first, "Second only run")

        assert not result.is_error, result.content
        assert result.data == {"query": "Second only run", "total": 0, "results": {}}
        for value in other_rows.values():
            assert value not in result.content

    def test_other_organization_rows_without_workspace_stay_hidden(self, tool_context):
        second = _context_in_new_organization("Second Search Org")
        # The second organization differs from the active one, so save() leaves
        # the workspace empty.
        project = make_project(
            second, name="Unassigned tracing project", workspace=None
        )
        trace = make_trace(second, project=project, name=SHARED_NAME)
        assert project.workspace_id is None

        result = _search(tool_context)

        assert not result.is_error, result.content
        assert result.data["total"] == 0
        assert str(trace.id) not in result.content
        assert project.name not in result.content

    def test_context_without_organization_matches_nothing(self, tool_context):
        _seed(tool_context, "First")
        context = ToolContext(
            user=tool_context.user,
            organization=None,
            workspace=tool_context.workspace,
        )

        result = _search(context)

        assert not result.is_error, result.content
        assert result.data["total"] == 0

    def test_default_workspace_caller_does_not_see_private_workspace_rows(
        self, tool_context
    ):
        from model_hub.models.experiments import ExperimentsTable
        from tracer.models.trace import Trace

        # Experiments and traces have no workspace column, so their managers do
        # not filter by workspace; only the search's own filter hides these.
        private = _context_in_private_workspace(tool_context, "Private Workspace")
        own_rows = _seed(tool_context, "Default")
        private_rows = _seed(private, "Private")
        assert ExperimentsTable.objects.filter(pk=private_rows["experiment"]).exists()
        assert Trace.objects.filter(pk=private_rows["trace"]).exists()

        _assert_sees_only(_search(tool_context), own_rows, private_rows)

    def test_context_without_organization_skips_rows_without_organization(
        self, tool_context
    ):
        from model_hub.models.run_prompt import PromptTemplate
        from model_hub.utils.workspace_scope import workspace_filter

        # PromptTemplate is the only searched model whose organization may be
        # empty, so only it can hold a row an empty organization would match.
        row = make_prompt_template(tool_context, name=SHARED_NAME, organization=None)
        # save() fills a missing organization from the active context; keep it
        # empty, as the row this case is about.
        PromptTemplate._base_manager.filter(pk=row.pk).update(organization=None)
        row.refresh_from_db()
        assert row.organization_id is None
        assert row.workspace_id == tool_context.workspace.id
        context = ToolContext(
            user=tool_context.user,
            organization=None,
            workspace=tool_context.workspace,
        )
        assert PromptTemplate.objects.filter(
            workspace_filter(context.workspace), organization=None, pk=row.pk
        ).exists()

        result = _search_entity(context, "prompt_templates")

        assert not result.is_error, result.content
        assert result.data == {"query": SHARED_NAME, "total": 0, "results": {}}
        assert str(row.id) not in result.content

    @pytest.mark.parametrize("entity_type", OTHER_ENTITY_TYPES)
    def test_other_handler_scopes_results_to_caller(self, two_callers, entity_type):
        first, second = two_callers
        first_row = _seed_entity(first, entity_type)
        second_row = _seed_entity(second, entity_type)

        first_result = _search_entity(first, entity_type)
        assert not first_result.is_error, first_result.content
        assert first_result.data["total"] == 1
        assert first_result.data["results"][entity_type] == [
            {"id": str(first_row.id), "name": SHARED_NAME}
        ]
        assert str(second_row.id) not in first_result.content

        second_result = _search_entity(second, entity_type)
        assert not second_result.is_error, second_result.content
        assert second_result.data["total"] == 1
        assert second_result.data["results"][entity_type] == [
            {"id": str(second_row.id), "name": SHARED_NAME}
        ]
        assert str(first_row.id) not in second_result.content

    @pytest.mark.parametrize("entity_type", OTHER_ENTITY_TYPES)
    def test_other_handler_returns_nothing_for_other_only_match(
        self, two_callers, entity_type
    ):
        first, second = two_callers
        other_row = _seed_entity(second, entity_type, name="Second only run")

        result = _search_entity(first, entity_type, query="Second only run")

        assert not result.is_error, result.content
        assert result.data == {"query": "Second only run", "total": 0, "results": {}}
        assert str(other_row.id) not in result.content

    @pytest.mark.parametrize("entity_type", OTHER_ENTITY_TYPES)
    def test_other_handler_scopes_workspaceless_caller_to_own_organization(
        self, tool_context, entity_type
    ):
        second = _context_in_new_organization("Second Search Org")
        own_row = _seed_entity(tool_context, entity_type)
        other_row = _seed_entity(second, entity_type)
        workspaceless = ToolContext(
            user=tool_context.user,
            organization=tool_context.organization,
            workspace=None,
        )

        result = _search_entity(workspaceless, entity_type)

        assert not result.is_error, result.content
        assert result.data["total"] == 1
        assert result.data["results"][entity_type] == [
            {"id": str(own_row.id), "name": SHARED_NAME}
        ]
        assert str(other_row.id) not in result.content

    @pytest.mark.parametrize("entity_type", OTHER_ENTITY_TYPES)
    def test_other_handler_hides_other_organization_rows_without_workspace(
        self, tool_context, entity_type
    ):
        second = _context_in_new_organization("Second Search Org")
        unassigned_second = ToolContext(
            user=second.user,
            organization=second.organization,
            workspace=None,
        )
        other_row = _seed_entity(unassigned_second, entity_type)
        assert other_row.workspace_id is None

        result = _search_entity(tool_context, entity_type)

        assert not result.is_error, result.content
        assert result.data == {"query": SHARED_NAME, "total": 0, "results": {}}
        assert str(other_row.id) not in result.content

    @pytest.mark.parametrize("entity_type", OTHER_ENTITY_TYPES)
    def test_other_handler_matches_nothing_without_organization(
        self, tool_context, entity_type
    ):
        own_row = _seed_entity(tool_context, entity_type)
        context = ToolContext(
            user=tool_context.user,
            organization=None,
            workspace=tool_context.workspace,
        )

        result = _search_entity(context, entity_type)

        assert not result.is_error, result.content
        assert result.data["total"] == 0
        assert str(own_row.id) not in result.content


def _member(organization, label, seats=()):
    """An organization Member with an active seat in each of ``seats``."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    user = User.objects.create_user(
        email=f"{label}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=f"{label} member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    for workspace in seats:
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=workspace,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=org_membership,
            is_active=True,
        )
    return user


def _without_workspace(user, organization):
    return ToolContext(user=user, organization=organization, workspace=None)


def _found_ids(result):
    assert not result.is_error, result.content
    return {row["id"] for rows in result.data["results"].values() for row in rows}


@pytest.mark.django_db
class TestSearchWithoutWorkspace:
    """A caller with an organization but no active workspace."""

    def _seed_default_and_private(self, tool_context):
        private = _context_in_private_workspace(
            tool_context, "Private Search Workspace"
        )
        default_rows = _seed(tool_context, "Default")
        private_rows = _seed(private, "Private")
        return default_rows, private_rows, private.workspace

    def test_member_seated_in_the_default_workspace_reads_only_it(self, tool_context):
        default_rows, private_rows, _ = self._seed_default_and_private(tool_context)
        member = _member(
            tool_context.organization, "search-member", [tool_context.workspace]
        )

        result = _search(_without_workspace(member, tool_context.organization))

        _assert_sees_only(result, default_rows, private_rows)

    def test_member_without_a_default_workspace_seat_reads_nothing(self, tool_context):
        _, _, private_workspace = self._seed_default_and_private(tool_context)
        member = _member(
            tool_context.organization, "private-member", [private_workspace]
        )

        result = _search(_without_workspace(member, tool_context.organization))

        assert not result.is_error, result.content
        assert result.data["total"] == 0

    def test_context_without_a_user_reads_nothing(self, tool_context):
        self._seed_default_and_private(tool_context)

        result = _search(_without_workspace(None, tool_context.organization))

        assert not result.is_error, result.content
        assert result.data["total"] == 0

    def test_owner_reads_every_workspace_of_the_organization(self, tool_context):
        default_rows, private_rows, _ = self._seed_default_and_private(tool_context)

        result = _search(
            _without_workspace(tool_context.user, tool_context.organization)
        )

        assert _found_ids(result) == {
            default_rows["experiment"],
            default_rows["trace"],
            private_rows["experiment"],
            private_rows["trace"],
        }

    @pytest.mark.parametrize("caller", ["owner", "member"])
    def test_caller_from_another_organization_reads_none(self, tool_context, caller):
        self._seed_default_and_private(tool_context)
        # A row with no workspace is in every default workspace's view, so only
        # the organization filter keeps it from the other organization.
        project = make_project(
            tool_context, name="Unassigned search project", workspace=None
        )
        # save() fills the workspace from the active context; keep it empty.
        type(project)._base_manager.filter(pk=project.pk).update(workspace=None)
        project.refresh_from_db()
        assert project.workspace_id is None
        make_trace(tool_context, project=project, name=SHARED_NAME)
        other = _context_in_new_organization("Other Search Org")
        user = other.user
        if caller == "member":
            user = _member(other.organization, "other-member", [other.workspace])

        result = _search(_without_workspace(user, other.organization))

        assert not result.is_error, result.content
        assert result.data["total"] == 0

    def test_member_reads_nothing_when_the_organization_has_no_default_workspace(
        self, tool_context
    ):
        organization = Organization.objects.create(name="No Default Search Org")
        owner = User.objects.create_user(
            email=f"no-default-owner-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="No default owner",
            organization=organization,
            organization_role=OrganizationRoles.OWNER,
        )
        workspace = Workspace.objects.create(
            name="Only Private Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=owner,
        )
        member = _member(organization, "no-default-member", [workspace])
        _seed(
            ToolContext(user=member, organization=organization, workspace=workspace),
            "Private",
        )

        result = _search(_without_workspace(member, organization))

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


@pytest.mark.django_db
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

    def _eval_template(self, name, owner, organization=None, workspace=None, **extra):
        from model_hub.models.evals_metric import EvalTemplate

        template = EvalTemplate.no_workspace_objects.create(
            name=name,
            owner=owner,
            organization=organization,
            workspace=workspace,
            eval_tags=["carry-test"],
            **extra,
        )
        # save() fills a missing organization and workspace from the active
        # context; keep the scope each case is about.
        EvalTemplate._base_manager.filter(pk=template.pk).update(
            organization=organization, workspace=workspace
        )
        return template

    def _seed_eval_templates(self, tool_context):
        other_workspace = Workspace.objects.create(
            name="Other Eval Workspace",
            organization=tool_context.organization,
            is_default=False,
            is_active=True,
            created_by=tool_context.user,
        )
        self._eval_template("zz-system-visible", "system")
        self._eval_template(
            "zz-workspace-visible",
            "user",
            tool_context.organization,
            tool_context.workspace,
        )
        self._eval_template(
            "zz-other-workspace",
            "user",
            tool_context.organization,
            other_workspace,
        )
        self._eval_template("zz-deleted-system", "system", deleted=True)
        self._eval_template("zz-orphan-user", "user")
        other_org = Organization.objects.create(name="Other Eval Org")
        self._eval_template("zz-other-org-system", "system", other_org)

    def test_read_schema_includes_system_and_workspace_eval_templates(
        self, tool_context
    ):
        self._seed_eval_templates(tool_context)

        result = run_tool("read_schema", {"entity_type": "evaluations"}, tool_context)

        assert not result.is_error, result.content
        assert "zz-system-visible" in result.content
        assert "zz-workspace-visible" in result.content

    def test_read_schema_does_not_include_other_workspace_templates(self, tool_context):
        self._seed_eval_templates(tool_context)

        result = run_tool("read_schema", {"entity_type": "evaluations"}, tool_context)

        assert not result.is_error, result.content
        assert "zz-other-workspace" not in result.content

    def test_read_schema_excludes_deleted_and_leaked_templates(self, tool_context):
        self._seed_eval_templates(tool_context)

        result = run_tool("read_schema", {"entity_type": "evaluations"}, tool_context)

        assert not result.is_error, result.content
        assert "zz-deleted-system" not in result.content
        assert "zz-orphan-user" not in result.content
        assert "zz-other-org-system" not in result.content

    def test_taxonomy_eval_types_includes_system_and_workspace_templates(
        self, tool_context
    ):
        self._seed_eval_templates(tool_context)

        result = run_tool("read_taxonomy", {"category": "eval_types"}, tool_context)

        assert not result.is_error, result.content
        assert "zz-system-visible" in result.content
        assert "zz-workspace-visible" in result.content

    def test_taxonomy_eval_types_excludes_other_workspace_templates(self, tool_context):
        self._seed_eval_templates(tool_context)

        result = run_tool("read_taxonomy", {"category": "eval_types"}, tool_context)

        assert not result.is_error, result.content
        assert "zz-other-workspace" not in result.content

    def test_taxonomy_eval_types_excludes_deleted_system_template(self, tool_context):
        self._seed_eval_templates(tool_context)

        result = run_tool("read_taxonomy", {"category": "eval_types"}, tool_context)

        assert not result.is_error, result.content
        assert "zz-deleted-system" not in result.content

    def test_taxonomy_eval_types_does_not_leak_orphan_or_other_org_templates(
        self, tool_context
    ):
        self._seed_eval_templates(tool_context)

        result = run_tool("read_taxonomy", {"category": "eval_types"}, tool_context)

        assert not result.is_error, result.content
        assert "zz-orphan-user" not in result.content
        assert "zz-other-org-system" not in result.content

    def _context_without_workspace(self, tool_context):
        # Before this change the tools read EvalTemplate.objects, scoped to the
        # organization with workspace IS NULL when no workspace is resolved.
        self._eval_template("zz-nows-system", "system")
        self._eval_template("zz-nows-org-template", "user", tool_context.organization)
        self._eval_template(
            "zz-nows-named-workspace",
            "user",
            tool_context.organization,
            tool_context.workspace,
        )
        return ToolContext(
            user=tool_context.user,
            organization=tool_context.organization,
            workspace=None,
        )

    def test_read_schema_without_workspace_lists_org_and_system_templates(
        self, tool_context
    ):
        context = self._context_without_workspace(tool_context)

        result = run_tool("read_schema", {"entity_type": "evaluations"}, context)

        assert not result.is_error, result.content
        assert "zz-nows-system" in result.content
        assert "zz-nows-org-template" in result.content
        assert "zz-nows-named-workspace" not in result.content

    def test_taxonomy_eval_types_without_workspace_lists_org_and_system_templates(
        self, tool_context
    ):
        context = self._context_without_workspace(tool_context)

        result = run_tool("read_taxonomy", {"category": "eval_types"}, context)

        assert not result.is_error, result.content
        assert "zz-nows-system" in result.content
        assert "zz-nows-org-template" in result.content
        assert "zz-nows-named-workspace" not in result.content

    def test_taxonomy_eval_types(self, tool_context):
        tool = registry.get("read_taxonomy")
        result = tool.run({"category": "eval_types"}, tool_context)

        # May have no templates in test db, but should not error
        assert not result.is_error

    def test_taxonomy_invalid_category(self, tool_context):
        tool = registry.get("read_taxonomy")
        result = tool.run({"category": "invalid"}, tool_context)

        assert result.is_error
