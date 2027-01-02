"""evaluate_with_agent only reads sources the caller's workspace can see.

The model clients are stubbed. A dataset row owned by the default workspace
of one organization is evaluated by its owner, by a user of another
organization, and by a user who only belongs to a sibling workspace of the
same organization. Only the owner's call reaches a model; the others are
answered before the row is read.
"""

import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_dataset_with_rows, make_project, make_trace
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.requires_ee

_ROW_VALUE = "synthetic-answer-5d81"
_CRITERIA = "Is the answer nonempty?"
_REFUSED = {"NOT_FOUND", "PERMISSION_DENIED"}

_ORCHESTRATOR_OUTPUT = {
    "result": {"result": "1.0", "confidence": 0.9, "explanation": "Nonempty."},
    "model_used": "flash",
    "eval_calls": 1,
    "resources_used": [],
    "drill_down_performed": False,
    "orchestrator_turns": 2,
    "token_usage": {},
}

_CLIENT_PATHS = (
    "ee.agenthub.eval_orchestrator.scout.TuringClient",
    "ee.agenthub.eval_orchestrator.scout.LLM",
    "ee.agenthub.eval_orchestrator.orchestrator.TuringClient",
    "ee.agenthub.eval_orchestrator.orchestrator.LLM",
)


@pytest.fixture(autouse=True)
def allow_agentic_eval_feature():
    with patch("tfc.ee_gating.check_ee_feature", return_value=None):
        yield


@pytest.fixture(autouse=True)
def allow_ai_credits():
    with patch(
        "ai_tools.tools.evaluations.evaluate_with_agent._usage_refusal",
        return_value=None,
    ):
        yield


@pytest.fixture
def model_clients():
    """Stub every model client the scout and the orchestrator can build."""
    with ExitStack() as stack:
        clients = [stack.enter_context(patch(path)) for path in _CLIENT_PATHS]
        for client in clients:
            client.return_value.chat_completion.return_value = "{}"
            client.return_value._get_completion_content.return_value = "{}"
            client.return_value.token_usage = {}
        run = stack.enter_context(
            patch(
                "ee.agenthub.eval_orchestrator.orchestrator.EvalOrchestrator.run",
                return_value=dict(_ORCHESTRATOR_OUTPUT),
            )
        )
        yield SimpleNamespace(clients=clients, run=run)


def _sent_prompts(model_clients) -> str:
    sent = []
    for client in model_clients.clients:
        instance = client.return_value
        for method in (instance.chat_completion, instance._get_completion_content):
            for call in method.call_args_list:
                for message in call.kwargs.get("messages", []):
                    sent.append(str(message.get("content", "")))
    return "\n".join(sent)


def _assert_no_model_calls(model_clients):
    for client in model_clients.clients:
        client.assert_not_called()
    model_clients.run.assert_not_called()


@pytest.fixture
def owned_row(tool_context):
    _, _, rows = make_dataset_with_rows(
        tool_context,
        row_data=[{"input": "What is 2 + 2?", "output": _ROW_VALUE}],
    )
    return rows[0]


@pytest.fixture
def owned_cell(owned_row):
    from model_hub.models.develop_dataset import Cell

    return Cell.objects.get(row=owned_row, value=_ROW_VALUE)


@pytest.fixture
def foreign_org_context(db):
    organization = Organization.objects.create(name="Foreign Organization")
    user = User.objects.create_user(
        email=f"foreign-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Foreign User",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    workspace = Workspace.objects.create(
        name="Foreign Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return ToolContext(user=user, organization=organization, workspace=workspace)


@pytest.fixture
def sibling_workspace(tool_context):
    return Workspace.objects.create(
        name="Sibling Workspace",
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )


@pytest.fixture
def sibling_workspace_context(tool_context, sibling_workspace):
    user = User.objects.create_user(
        email=f"sibling-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Sibling User",
        organization=tool_context.organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    return ToolContext(
        user=user,
        organization=tool_context.organization,
        workspace=sibling_workspace,
    )


def _evaluate(source_id, scope, context):
    return run_tool(
        "evaluate_with_agent",
        {"source_id": str(source_id), "input_scope": scope, "criteria": _CRITERIA},
        context,
    )


@pytest.fixture(autouse=True)
def readable_knowledge_bases():
    """The search itself is covered in test_knowledge_base_search.py."""
    from model_hub.services.knowledge_base_search import Contents, Found, Passage

    with patch(
        "model_hub.services.knowledge_base_search.closest_passages",
        return_value=Found([Passage("Discount < 5%", 0.4, "a")], Contents(ready=1)),
    ) as search:
        yield search


def _make_kb(organization, workspace, name):
    from model_hub.models.develop_dataset import Files, KnowledgeBaseFile

    kb = KnowledgeBaseFile.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        status="Completed",
        created_by="Test User",
    )
    if workspace is None:
        # The post-save hook can fill in the ambient default workspace.
        KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(workspace=None)
    kb.refresh_from_db()
    assert kb.organization_id == organization.id
    if workspace is None:
        assert kb.workspace_id is None
    assert kb.workspace == workspace
    kb.files.add(Files.objects.create(name="policy.pdf", status="Completed"))
    return kb


def _evaluate_with_kb(source_id, scope, context, kb_id):
    return run_tool(
        "evaluate_with_agent",
        {
            "source_id": str(source_id),
            "input_scope": scope,
            "criteria": _CRITERIA,
            "kb_id": str(kb_id),
        },
        context,
    )


class TestEvaluateWithAgentSourceScope:
    def test_owner_evaluation_reads_the_row(
        self, tool_context, owned_row, model_clients
    ):
        result = _evaluate(owned_row.id, "dataset_row", tool_context)

        assert not result.is_error, result.content
        assert result.data["result"] == "1.0"
        assert _ROW_VALUE in _sent_prompts(model_clients)
        model_clients.run.assert_called_once()

    @pytest.mark.parametrize("scope", ["dataset_row", "cell"])
    def test_other_organization_is_refused_without_model_calls(
        self, scope, owned_row, owned_cell, foreign_org_context, model_clients
    ):
        source = owned_row if scope == "dataset_row" else owned_cell

        result = _evaluate(source.id, scope, foreign_org_context)

        assert result.is_error
        assert result.error_code in _REFUSED
        assert _ROW_VALUE not in result.content
        _assert_no_model_calls(model_clients)

    @pytest.mark.parametrize("scope", ["dataset_row", "cell"])
    def test_sibling_workspace_is_refused_without_model_calls(
        self, scope, owned_row, owned_cell, sibling_workspace_context, model_clients
    ):
        source = owned_row if scope == "dataset_row" else owned_cell

        result = _evaluate(source.id, scope, sibling_workspace_context)

        assert result.is_error
        assert result.error_code in _REFUSED
        assert _ROW_VALUE not in result.content
        _assert_no_model_calls(model_clients)

    def test_owner_trace_is_evaluated(self, tool_context, model_clients):
        trace = make_trace(tool_context)

        result = _evaluate(trace.id, "trace", tool_context)

        assert not result.is_error, result.content
        model_clients.run.assert_called_once()

    @pytest.mark.parametrize(
        "caller", ["foreign_org_context", "sibling_workspace_context"]
    )
    def test_trace_outside_caller_scope_is_refused(
        self, request, caller, tool_context, model_clients
    ):
        trace = make_trace(tool_context)

        result = _evaluate(trace.id, "trace", request.getfixturevalue(caller))

        assert result.is_error
        assert result.error_code in _REFUSED
        _assert_no_model_calls(model_clients)

    def test_malformed_source_id_is_not_found(self, tool_context, model_clients):
        result = _evaluate("not-a-uuid", "dataset_row", tool_context)

        assert result.is_error
        assert result.error_code == "NOT_FOUND"
        _assert_no_model_calls(model_clients)


class TestOrchestratorInspectScope:
    """inspect_data takes a model-chosen id, so it is held to the caller's
    workspace even when the evaluated source itself is visible."""

    def test_inspect_cannot_reach_a_row_outside_the_caller_workspace(
        self, tool_context, owned_row, sibling_workspace, model_clients
    ):
        from ee.agenthub.eval_orchestrator import EvalConfig, EvalOrchestrator

        sibling_tool_context = ToolContext(
            user=tool_context.user,
            organization=tool_context.organization,
            workspace=sibling_workspace,
        )
        _, _, sibling_rows = make_dataset_with_rows(
            sibling_tool_context,
            row_data=[{"input": "Own question", "output": "own answer"}],
        )
        own_row = sibling_rows[0]

        orchestrator = EvalOrchestrator(
            eval_config=EvalConfig(
                criteria=_CRITERIA,
                input_scope="dataset_row",
                source_id=str(own_row.id),
                organization_id=str(tool_context.organization.id),
                workspace=sibling_workspace,
            ),
            scout_brief={"available_resources": {}},
        )

        own = orchestrator._execute_tool(
            "inspect_data",
            {
                "target_type": "dataset_row",
                "target_id": str(own_row.id),
                "depth": "detail",
            },
        )
        other = orchestrator._execute_tool(
            "inspect_data",
            {
                "target_type": "dataset_row",
                "target_id": str(owned_row.id),
                "depth": "detail",
            },
        )

        assert own.get("row_id") == str(own_row.id)
        assert "error" in other
        assert _ROW_VALUE not in str(other)


class TestOrchestratorKnowledgeBaseWorkspaceScope:
    """evaluate_with_agent and EvalOrchestrator limit knowledge-base access to
    the caller's workspace and organization."""

    def test_sibling_workspace_caller_only_reaches_own_workspace_kb(
        self,
        tool_context,
        sibling_workspace,
        sibling_workspace_context,
        foreign_org_context,
        model_clients,
    ):
        own_project = make_project(
            sibling_workspace_context, name="Sibling KB Eval Project"
        )
        own_trace = make_trace(sibling_workspace_context, project=own_project)
        other_private_workspace = Workspace.objects.create(
            name="Second Private KB Workspace",
            organization=tool_context.organization,
            is_default=False,
            is_active=True,
            created_by=tool_context.user,
        )

        own_kb = _make_kb(
            sibling_workspace_context.organization,
            sibling_workspace,
            "Sibling Workspace Policies",
        )
        default_kb = _make_kb(
            tool_context.organization,
            tool_context.workspace,
            "Default Workspace Policies",
        )
        other_private_kb = _make_kb(
            tool_context.organization,
            other_private_workspace,
            "Other Private Policies",
        )
        unassigned_kb = _make_kb(
            tool_context.organization,
            None,
            "Org Unassigned Policies",
        )
        foreign_kb = _make_kb(
            foreign_org_context.organization,
            foreign_org_context.workspace,
            "Foreign Org Policies",
        )

        for disallowed_kb in (default_kb, other_private_kb, unassigned_kb, foreign_kb):
            result = _evaluate_with_kb(
                own_trace.id, "trace", sibling_workspace_context, disallowed_kb.id
            )
            assert result.is_error
            assert result.error_code == "NOT_FOUND"
            assert result.data is None
            assert disallowed_kb.name not in result.content
            assert disallowed_kb.name not in _sent_prompts(model_clients)
            _assert_no_model_calls(model_clients)

        malformed = _evaluate_with_kb(
            own_trace.id, "trace", sibling_workspace_context, "not-a-uuid"
        )
        assert malformed.is_error
        assert malformed.error_code == "NOT_FOUND"
        _assert_no_model_calls(model_clients)

        allowed = _evaluate_with_kb(
            own_trace.id, "trace", sibling_workspace_context, own_kb.id
        )
        assert not allowed.is_error, allowed.content
        assert allowed.data["result"] == "1.0"
        assert own_kb.name in _sent_prompts(model_clients)
        model_clients.run.assert_called_once()

    def test_default_workspace_caller_sees_default_and_unassigned_kbs_only(
        self,
        tool_context,
        sibling_workspace,
        foreign_org_context,
        model_clients,
    ):
        assert tool_context.workspace.is_default
        own_project = make_project(tool_context, name="Default KB Eval Project")
        own_trace = make_trace(tool_context, project=own_project)

        default_kb = _make_kb(
            tool_context.organization,
            tool_context.workspace,
            "Default Workspace Policies",
        )
        unassigned_kb = _make_kb(
            tool_context.organization,
            None,
            "Org Unassigned Policies",
        )
        sibling_kb = _make_kb(
            tool_context.organization,
            sibling_workspace,
            "Sibling Workspace Policies",
        )
        foreign_unassigned_kb = _make_kb(
            foreign_org_context.organization,
            None,
            "Foreign Unassigned Policies",
        )
        foreign_default_kb = _make_kb(
            foreign_org_context.organization,
            foreign_org_context.workspace,
            "Foreign Default Policies",
        )

        for disallowed_kb in (sibling_kb, foreign_unassigned_kb, foreign_default_kb):
            result = _evaluate_with_kb(
                own_trace.id, "trace", tool_context, disallowed_kb.id
            )
            assert result.is_error
            assert result.error_code == "NOT_FOUND"
            assert result.data is None
            assert disallowed_kb.name not in result.content
            _assert_no_model_calls(model_clients)

        first_allowed = _evaluate_with_kb(
            own_trace.id, "trace", tool_context, default_kb.id
        )
        assert not first_allowed.is_error, first_allowed.content
        assert default_kb.name in _sent_prompts(model_clients)
        assert model_clients.run.call_count == 1

        second_allowed = _evaluate_with_kb(
            own_trace.id, "trace", tool_context, unassigned_kb.id
        )
        assert not second_allowed.is_error, second_allowed.content
        assert unassigned_kb.name in _sent_prompts(model_clients)
        assert model_clients.run.call_count == 2

    def test_orchestrator_search_kb_only_reaches_connected_workspace_kb(
        self,
        tool_context,
        sibling_workspace,
        sibling_workspace_context,
        foreign_org_context,
        model_clients,
    ):
        from ee.agenthub.eval_orchestrator import EvalConfig, EvalOrchestrator

        own_project = make_project(
            sibling_workspace_context, name="Orchestrator KB Scope Project"
        )
        own_trace = make_trace(sibling_workspace_context, project=own_project)
        own_kb = _make_kb(
            sibling_workspace_context.organization,
            sibling_workspace,
            "Sibling Policies",
        )
        default_kb = _make_kb(
            tool_context.organization,
            tool_context.workspace,
            "Default Policies",
        )
        foreign_kb = _make_kb(
            foreign_org_context.organization,
            foreign_org_context.workspace,
            "Foreign Policies",
        )

        orchestrator = EvalOrchestrator(
            eval_config=EvalConfig(
                criteria=_CRITERIA,
                input_scope="trace",
                source_id=str(own_trace.id),
                kb_id=str(own_kb.id),
                organization_id=str(sibling_workspace_context.organization_id),
                workspace=sibling_workspace,
            ),
            scout_brief={
                "available_resources": {"knowledge_bases": [{"id": str(own_kb.id)}]}
            },
        )
        unconnected = EvalOrchestrator(
            eval_config=EvalConfig(
                criteria=_CRITERIA,
                input_scope="trace",
                source_id=str(own_trace.id),
                kb_id=None,
                organization_id=str(sibling_workspace_context.organization_id),
                workspace=sibling_workspace,
            ),
            scout_brief={"available_resources": {}},
        )

        with patch("model_hub.utils.kb_indexer.KBIndexer") as indexer:
            indexer.return_value.search.return_value = [
                {"chunk_text": "synthetic-kb-chunk"}
            ]

            for other_kb in (default_kb, foreign_kb):
                denied = orchestrator._execute_tool(
                    "search_kb",
                    {"query": "policy", "kb_id": str(other_kb.id)},
                )
                assert denied == {"error": "Knowledge base not found.", "chunks": []}
                assert "synthetic-kb-chunk" not in str(denied)

            for kb in (own_kb, default_kb):
                no_kb = unconnected._execute_tool(
                    "search_kb",
                    {"query": "policy", "kb_id": str(kb.id)},
                )
                assert no_kb == {"error": "Tool not available: search_kb"}

            indexer.return_value.search.assert_not_called()

            connected = orchestrator._execute_tool(
                "search_kb",
                {"query": "policy", "kb_id": str(own_kb.id)},
            )
            assert connected["kb_id"] == str(own_kb.id)
            assert connected["chunks"] == [{"chunk_text": "synthetic-kb-chunk"}]
            indexer.return_value.search.assert_called_once_with(
                kb_id=str(own_kb.id), query="policy", top_k=5
            )

    def test_orchestrator_search_kb_checks_ownership_of_its_connected_kb(
        self,
        tool_context,
        sibling_workspace,
        sibling_workspace_context,
        foreign_org_context,
        model_clients,
    ):
        """A knowledge base connected to the evaluation is still searched only
        when it belongs to the caller's workspace and organization."""
        from ee.agenthub.eval_orchestrator import EvalConfig, EvalOrchestrator

        own_project = make_project(
            sibling_workspace_context, name="Orchestrator KB Ownership Project"
        )
        own_trace = make_trace(sibling_workspace_context, project=own_project)
        default_kb = _make_kb(
            tool_context.organization,
            tool_context.workspace,
            "Default Policies",
        )
        foreign_kb = _make_kb(
            foreign_org_context.organization,
            foreign_org_context.workspace,
            "Foreign Policies",
        )

        with patch("model_hub.utils.kb_indexer.KBIndexer") as indexer:
            indexer.return_value.search.return_value = [
                {"chunk_text": "synthetic-kb-chunk"}
            ]

            for connected_kb in (default_kb, foreign_kb):
                orchestrator = EvalOrchestrator(
                    eval_config=EvalConfig(
                        criteria=_CRITERIA,
                        input_scope="trace",
                        source_id=str(own_trace.id),
                        kb_id=str(connected_kb.id),
                        organization_id=str(sibling_workspace_context.organization_id),
                        workspace=sibling_workspace,
                    ),
                    scout_brief={"available_resources": {}},
                )
                result = orchestrator._execute_tool(
                    "search_kb",
                    {"query": "policy", "kb_id": str(connected_kb.id)},
                )
                assert result == {"error": "Knowledge base not found.", "chunks": []}
                assert "synthetic-kb-chunk" not in str(result)

            indexer.return_value.search.assert_not_called()
