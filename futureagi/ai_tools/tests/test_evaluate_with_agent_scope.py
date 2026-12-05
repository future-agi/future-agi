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
from ai_tools.tests.fixtures import make_dataset_with_rows, make_trace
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
    allowed = SimpleNamespace(allowed=True, reason="", error_code="")
    with patch("ee.usage.services.metering.check_usage", return_value=allowed):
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
