"""
Tests for the evaluate_with_agent MCP tool.

The tool wires together EvalScout → EvalOrchestrator, both of which make
real LLM calls. All AI components are mocked here so the tests stay fast,
deterministic, and free of external dependencies. What we're testing:

  1. Input validation (invalid scope, missing required params)
  2. Happy-path wiring: scout → orchestrator → formatted result
  3. Choices handling: numeric scoring vs. categorical labels
  4. Optional params: kb_id, eval_template_id passed through correctly
  5. Error propagation: orchestrator exception surfaces cleanly
"""

import sys
import uuid
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_dataset_with_rows, make_trace
from tfc.ee_gating import EEFeature, FeatureUnavailable

# ---------------------------------------------------------------------------
# Helpers / constants
# ---------------------------------------------------------------------------

_FAKE_TRACE_ID = str(uuid.uuid4())
_FAKE_SPAN_ID = str(uuid.uuid4())
_FAKE_TEMPLATE_ID = str(uuid.uuid4())

_EMPTY_RESOURCES = {"knowledge_bases": [], "feedback_count": 0, "mcp_tools": []}

_SCOUT_BRIEF = {
    "complexity": "simple",
    "recommended_model": "flash",
    "criteria_needs_formalization": False,
    "data_plan": {"sufficient": True, "needs_drill_down": [], "relevant_areas": []},
    "resource_plan": {
        "use_kb": False,
        "kb_query_hints": [],
        "use_feedback": False,
        "use_mcp_tools": [],
    },
    "reasoning": "Simple criteria, no extra resources needed.",
    "available_resources": _EMPTY_RESOURCES,
}

_ORCHESTRATOR_OUTPUT = {
    "result": {
        "result": "Passed",
        "confidence": 0.9,
        "explanation": "The response was clear and helpful.",
    },
    "model_used": "flash",
    "eval_calls": 1,
    "resources_used": [],
    "drill_down_performed": False,
    "orchestrator_turns": 3,
    "token_usage": {
        "scout": {"prompt_tokens": 100, "completion_tokens": 50},
        "orchestrator": {"prompt_tokens": 500, "completion_tokens": 200},
        "eval_calls": {"prompt_tokens": 300, "completion_tokens": 100},
        "total": {"prompt_tokens": 900, "completion_tokens": 350, "total_tokens": 1250},
    },
}


def _ai_patches():
    """Context manager that mocks all external AI/DB calls made by the tool."""
    return (
        patch(
            "ee.agenthub.eval_orchestrator.utils.gather_available_resources",
            return_value=_EMPTY_RESOURCES,
        ),
        patch(
            "ee.agenthub.eval_orchestrator.utils.build_input_summary",
            return_value="TRACE: test-trace\nInput: Hello\nOutput: World",
        ),
        patch(
            "ee.agenthub.eval_orchestrator.EvalScout",
        ),
        patch(
            "ee.agenthub.eval_orchestrator.EvalOrchestrator",
        ),
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def owned_sources(tool_context):
    """Wiring controls reference real caller-owned rows, not unknown ids."""
    from model_hub.models.develop_dataset import Cell, KnowledgeBaseFile
    from tracer.models.observation_span import ObservationSpan
    from tracer.models.trace_session import TraceSession

    trace = make_trace(tool_context, id=_FAKE_TRACE_ID)
    span = ObservationSpan.no_workspace_objects.create(
        id=_FAKE_SPAN_ID,
        project=trace.project,
        trace=trace,
        name="test-span",
        observation_type="llm",
    )
    session = TraceSession.no_workspace_objects.create(
        project=trace.project, name="test-session"
    )
    _, columns, rows = make_dataset_with_rows(tool_context)
    cell = Cell.no_workspace_objects.get(row=rows[0], column=columns[0])
    KnowledgeBaseFile.no_workspace_objects.create(
        id=_FAKE_KB_ID,
        name="Test reference",
        organization=tool_context.organization,
        workspace=tool_context.workspace,
    )
    return {
        "trace": str(trace.pk),
        "span": str(span.pk),
        "session": str(session.pk),
        "dataset_row": str(rows[0].pk),
        "cell": str(cell.pk),
    }


@pytest.fixture
def trace(tool_context):
    return make_trace(tool_context)


def _make_kb(tool_context, workspace, name="Eval Policies"):
    return KnowledgeBaseFile.objects.create(
        name=name,
        organization=tool_context.organization,
        workspace=workspace,
        created_by="Test User",
    )


@pytest.fixture
def knowledge_base(tool_context):
    """A knowledge base in the caller's workspace."""
    return _make_kb(tool_context, tool_context.workspace)


@pytest.fixture
def span(trace):
    from tracer.models.observation_span import ObservationSpan

    return ObservationSpan.objects.create(
        id="eval-tool-span",
        project=trace.project,
        trace=trace,
        name="eval-tool-span",
        observation_type="llm",
    )


@pytest.fixture
def knowledge_base(tool_context):
    from model_hub.models.develop_dataset import KnowledgeBaseFile

    return KnowledgeBaseFile.objects.create(
        name="Evaluation knowledge base",
        organization=tool_context.organization,
        workspace=tool_context.workspace,
    )


@pytest.fixture
def scoped_sources(tool_context, trace, span):
    """Persist each source in the caller's scope; only AI work is mocked."""
    from model_hub.models.develop_dataset import Cell
    from tracer.models.trace_session import TraceSession

    session = TraceSession.objects.create(project=trace.project)
    _, columns, rows = make_dataset_with_rows(tool_context)
    cell = Cell.objects.get(row=rows[0], column=columns[0])
    return {
        "span": str(span.id),
        "trace": str(trace.id),
        "session": str(session.id),
        "dataset_row": str(rows[0].id),
        "cell": str(cell.id),
    }


@pytest.fixture
def mock_orchestrator():
    """Mock scout + orchestrator returning canned output."""
    with (
        patch(
            "ee.agenthub.eval_orchestrator.utils.gather_available_resources",
            return_value=_EMPTY_RESOURCES,
        ),
        patch(
            "ee.agenthub.eval_orchestrator.utils.build_input_summary",
            return_value="TRACE: test-trace",
        ),
        patch("ee.agenthub.eval_orchestrator.EvalScout") as MockScout,
        patch("ee.agenthub.eval_orchestrator.EvalOrchestrator") as MockOrchestrator,
    ):
        MockScout.return_value.run.return_value = dict(_SCOUT_BRIEF)
        MockOrchestrator.return_value.run.return_value = dict(_ORCHESTRATOR_OUTPUT)
        yield MockScout, MockOrchestrator


@pytest.fixture(autouse=True)
def allow_agentic_eval_feature():
    """Default tests assume evaluate_with_agent is available."""
    with patch("tfc.ee_gating.check_ee_feature", return_value=None):
        yield


@pytest.fixture(autouse=True)
def allow_any_source():
    """These tests use made-up source ids; the source lookup is covered in
    test_evaluate_with_agent_scope.py."""
    with patch(
        "ai_tools.tools.evaluations.evaluate_with_agent._source_is_visible",
        return_value=True,
    ):
        yield


@pytest.fixture(autouse=True)
def allow_ai_credits():
    """The credit check and the charge are covered in
    test_evaluate_with_agent_billing.py."""
    with patch(
        "ai_tools.tools.evaluations.evaluate_with_agent._usage_refusal",
        return_value=None,
    ):
        yield


# ---------------------------------------------------------------------------
# 1. Input validation
# ---------------------------------------------------------------------------


class TestInputValidation:
    def test_blocked_when_agentic_eval_not_allowed(self, tool_context, trace):
        with patch("tfc.ee_gating.check_ee_feature") as mock_check:
            mock_check.side_effect = FeatureUnavailable(
                EEFeature.AGENTIC_EVAL,
                detail="Agentic evaluation requires Boost plan",
            )

            result = run_tool(
                "evaluate_with_agent",
                {
                    "source_id": str(trace.id),
                    "input_scope": "trace",
                    "criteria": "Is it helpful?",
                },
                tool_context,
            )

            assert result.is_error
            assert result.error_code == "ENTITLEMENT_DENIED"
            assert result.data == {
                "feature": EEFeature.AGENTIC_EVAL.value,
                "upgrade_required": True,
            }
            mock_check.assert_called_once_with(
                EEFeature.AGENTIC_EVAL, org_id=str(tool_context.organization.id)
            )

    def test_ee_agenthub_import_failure_returns_unavailable(
        self, tool_context, trace, monkeypatch
    ):
        """Both lanes: entitled org but ee.agenthub missing degrades to
        feature-unavailable (the open-build path), it does not crash."""
        monkeypatch.setitem(sys.modules, "ee.agenthub.eval_orchestrator", None)
        with patch("tfc.ee_gating.check_ee_feature", return_value=None):
            result = run_tool(
                "evaluate_with_agent",
                {
                    "source_id": str(trace.id),
                    "input_scope": "trace",
                    "criteria": "Is it helpful?",
                },
                tool_context,
            )
        assert result.is_error
        assert result.error_code == "ENTITLEMENT_DENIED"

    @pytest.mark.requires_ee
    def test_invalid_scope_returns_error(self, tool_context, trace):
        result = run_tool(
            "evaluate_with_agent",
            {
                "source_id": str(trace.id),
                "input_scope": "banana",
                "criteria": "Is it helpful?",
            },
            tool_context,
        )
        assert result.is_error
        assert "banana" in result.content
        assert "input_scope" in result.content

    @pytest.mark.requires_ee
    def test_all_valid_scopes_accepted(
        self, tool_context, mock_orchestrator, owned_sources
    ):
        for scope in ("span", "trace", "session", "dataset_row", "cell"):
            result = run_tool(
                "evaluate_with_agent",
                {
                    "source_id": owned_sources[scope],
                    "input_scope": scope,
                    "criteria": "Is it good?",
                },
                tool_context,
            )
            assert not result.is_error, (
                f"Scope '{scope}' unexpectedly failed: {result.content}"
            )


@pytest.mark.requires_ee
class TestCellSourceScope:
    @pytest.mark.parametrize("nullable_dataset", [False, True])
    @pytest.mark.parametrize(
        "scope",
        [
            "own",
            "organization",
            "workspace",
            "dataset_deleted",
            "row_deleted",
            "column_deleted",
            "cell_deleted",
            "column_mismatch",
            "dataset_mismatch",
        ],
    )
    def test_cell_source_authorization(
        self, tool_context, owned_sources, mock_orchestrator, nullable_dataset, scope
    ):
        from accounts.models import Organization
        from accounts.models.workspace import Workspace
        from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

        cell = Cell.no_workspace_objects.select_related("row", "column").get(
            pk=owned_sources["cell"]
        )
        dataset_id = cell.row.dataset_id
        if nullable_dataset:
            Cell.no_workspace_objects.filter(pk=cell.pk).update(dataset=None)
        if scope == "organization":
            other = Organization.objects.create(name="Other organization")
            Dataset.no_workspace_objects.filter(pk=dataset_id).update(
                organization=other
            )
        elif scope == "workspace":
            other = Workspace.no_workspace_objects.create(
                name="Other workspace",
                organization=tool_context.organization,
                created_by=tool_context.user,
                is_default=False,
                is_active=True,
            )
            Dataset.no_workspace_objects.filter(pk=dataset_id).update(workspace=other)
        elif scope.endswith("_deleted"):
            model, pk = {
                "dataset_deleted": (Dataset, dataset_id),
                "row_deleted": (Row, cell.row_id),
                "column_deleted": (Column, cell.column_id),
                "cell_deleted": (Cell, cell.pk),
            }[scope]
            model.no_workspace_objects.filter(pk=pk).update(deleted=True)
        elif scope in ("column_mismatch", "dataset_mismatch"):
            other, _, _ = make_dataset_with_rows(tool_context, name="Other dataset")
            if scope == "column_mismatch":
                Column.no_workspace_objects.filter(pk=cell.column_id).update(
                    dataset=other
                )
            else:
                Cell.no_workspace_objects.filter(pk=cell.pk).update(dataset=other)

        scout, orchestrator = mock_orchestrator
        result = run_tool(
            "evaluate_with_agent",
            {
                "source_id": str(cell.pk),
                "input_scope": "cell",
                "criteria": "Is it good?",
            },
            tool_context,
        )
        if scope == "own":
            assert not result.is_error, result.content
            scout.return_value.run.assert_called_once()
            orchestrator.return_value.run.assert_called_once()
            config = orchestrator.call_args.kwargs["eval_config"]
            assert config.organization_id == str(tool_context.organization_id)
        else:
            assert result.is_error and result.error_code == "NOT_FOUND", result
            scout.assert_not_called()
            orchestrator.assert_not_called()

    @pytest.mark.parametrize(
        "target_type", ["cell", "dataset_row", "span", "trace", "session"]
    )
    @pytest.mark.parametrize("foreign", [False, True])
    def test_nullable_cell_inspection_keeps_caller_organization(
        self, tool_context, owned_sources, target_type, foreign
    ):
        from django.core.exceptions import ObjectDoesNotExist

        from accounts.models import Organization
        from ee.agenthub.eval_orchestrator import EvalConfig, EvalOrchestrator
        from model_hub.models.develop_dataset import Cell, Dataset
        from tfc.middleware.workspace_context import clear_workspace_context
        from tracer.models.project import Project

        source = Cell.no_workspace_objects.get(pk=owned_sources["cell"])
        Cell.no_workspace_objects.filter(pk=source.pk).update(dataset=None)
        with (
            patch("ee.agenthub.eval_orchestrator.orchestrator.TuringClient"),
            patch("ee.agenthub.eval_orchestrator.orchestrator.LLM"),
        ):
            evaluator = EvalOrchestrator(
                eval_config=EvalConfig(
                    criteria="Is it good?",
                    input_scope="cell",
                    source_id=str(source.pk),
                    organization_id=str(tool_context.organization_id),
                    workspace=tool_context.workspace,
                ),
                scout_brief=dict(_SCOUT_BRIEF),
            )
        # Keep the authenticated actor when deliberately removing ambient scope.
        evaluator.eval_config.user = tool_context.user
        # Inspect real rows without ambient tenancy masking a missing org filter.
        clear_workspace_context()
        if foreign:
            other = Organization.objects.create(name="Other organization")
            Dataset.no_workspace_objects.filter(pk=source.row.dataset_id).update(
                organization=other
            )
            Project.no_workspace_objects.filter(
                organization=tool_context.organization
            ).update(organization=other)
            with pytest.raises(ObjectDoesNotExist):
                evaluator._tool_inspect_data(
                    target_type, owned_sources[target_type], "detail"
                )
        else:
            result = evaluator._tool_inspect_data(
                target_type, owned_sources[target_type], "detail"
            )
            assert result
            if target_type == "cell":
                assert result["cell_id"] == str(source.pk)
                assert result["value"] == source.value
        assert evaluator._org_id == str(tool_context.organization_id)

    def test_caller_organization_takes_precedence(self, tool_context, owned_sources):
        from accounts.models import Organization
        from ee.agenthub.eval_orchestrator import EvalConfig, EvalOrchestrator

        other = Organization.objects.create(name="Other organization")
        evaluator = EvalOrchestrator.__new__(EvalOrchestrator)
        evaluator.eval_config = EvalConfig(
            criteria="Is it good?",
            input_scope="cell",
            source_id=owned_sources["cell"],
            organization_id=str(other.pk),
        )
        assert evaluator._resolve_organization_id() == str(other.pk)


# ---------------------------------------------------------------------------
# 2. Happy path
# ---------------------------------------------------------------------------


class TestHappyPath:
    pytestmark = pytest.mark.requires_ee

    def test_returns_result_and_explanation(
        self, tool_context, trace, mock_orchestrator
    ):
        result = run_tool(
            "evaluate_with_agent",
            {
                "source_id": str(trace.id),
                "input_scope": "trace",
                "criteria": "Is the response helpful?",
            },
            tool_context,
        )

        assert not result.is_error
        assert "Passed" in result.content
        assert "The response was clear and helpful." in result.content
        assert "90%" in result.content  # confidence formatted as percentage

    def test_result_data_structure(self, tool_context, trace, mock_orchestrator):
        result = run_tool(
            "evaluate_with_agent",
            {
                "source_id": str(trace.id),
                "input_scope": "trace",
                "criteria": "Is the response helpful?",
            },
            tool_context,
        )

        assert result.data["result"] == "Passed"
        assert result.data["confidence"] == 0.9
        assert result.data["model_used"] == "flash"
        assert result.data["orchestrator_turns"] == 3
        assert result.data["eval_calls"] == 1

    def test_scout_called_before_orchestrator(
        self, tool_context, trace, mock_orchestrator
    ):
        MockScout, MockOrchestrator = mock_orchestrator

        run_tool(
            "evaluate_with_agent",
            {
                "source_id": str(trace.id),
                "input_scope": "trace",
                "criteria": "Is the response helpful?",
            },
            tool_context,
        )

        MockScout.return_value.run.assert_called_once()
        MockOrchestrator.return_value.run.assert_called_once()

    def test_scout_brief_enriched_with_available_resources(
        self, tool_context, trace, mock_orchestrator
    ):
        """Orchestrator must receive scout_brief with available_resources set."""
        MockScout, MockOrchestrator = mock_orchestrator

        run_tool(
            "evaluate_with_agent",
            {
                "source_id": str(trace.id),
                "input_scope": "trace",
                "criteria": "Check helpfulness",
            },
            tool_context,
        )

        _, kwargs = MockOrchestrator.call_args
        brief = kwargs.get("scout_brief") or MockOrchestrator.call_args[0][1]
        assert "available_resources" in brief

    def test_content_includes_source_id_and_criteria(
        self, tool_context, trace, mock_orchestrator
    ):
        result = run_tool(
            "evaluate_with_agent",
            {
                "source_id": str(trace.id),
                "input_scope": "trace",
                "criteria": "Is the response helpful?",
            },
            tool_context,
        )

        assert str(trace.id) in result.content
        assert "Is the response helpful?" in result.content


# ---------------------------------------------------------------------------
# 3. Choices handling
# ---------------------------------------------------------------------------


class TestChoices:
    pytestmark = pytest.mark.requires_ee

    def test_numeric_scoring_mode_when_no_choices(self, tool_context, span):
        """With no choices, the tool passes choices=None → orchestrator defaults to 0–1 scoring."""
        with (
            patch(
                "ee.agenthub.eval_orchestrator.utils.gather_available_resources",
                return_value=_EMPTY_RESOURCES,
            ),
            patch(
                "ee.agenthub.eval_orchestrator.utils.build_input_summary",
                return_value="SPAN: test",
            ),
            patch("ee.agenthub.eval_orchestrator.EvalScout") as MockScout,
            patch("ee.agenthub.eval_orchestrator.EvalOrchestrator") as MockOrchestrator,
        ):
            numeric_output = dict(_ORCHESTRATOR_OUTPUT)
            numeric_output["result"] = {
                "result": "0.8",
                "confidence": 0.95,
                "explanation": "Good",
            }
            MockScout.return_value.run.return_value = dict(_SCOUT_BRIEF)
            MockOrchestrator.return_value.run.return_value = numeric_output

            result = run_tool(
                "evaluate_with_agent",
                {
                    "source_id": str(span.id),
                    "input_scope": "span",
                    "criteria": "Rate response quality",
                    # no choices → numeric mode
                },
                tool_context,
            )

            assert not result.is_error
            assert "0.8" in result.content
            _, kwargs = MockOrchestrator.call_args
            eval_config = kwargs.get("eval_config") or MockOrchestrator.call_args[0][0]
            assert eval_config.choices is None

    def test_categorical_choices_passed_through(
        self, tool_context, span, mock_orchestrator
    ):
        MockScout, MockOrchestrator = mock_orchestrator

        run_tool(
            "evaluate_with_agent",
            {
                "source_id": str(span.id),
                "input_scope": "span",
                "criteria": "Did the agent follow instructions?",
                "choices": ["Passed", "Failed"],
            },
            tool_context,
        )

        _, kwargs = MockOrchestrator.call_args
        eval_config = kwargs.get("eval_config") or MockOrchestrator.call_args[0][0]
        assert eval_config.choices == ["Passed", "Failed"]


# ---------------------------------------------------------------------------
# 4. Optional params: kb_id and eval_template_id
# ---------------------------------------------------------------------------


class TestOptionalParams:
    pytestmark = pytest.mark.requires_ee

    def test_kb_id_passed_to_gather_resources(
        self, tool_context, trace, knowledge_base
    ):
        with (
            patch(
                "ee.agenthub.eval_orchestrator.utils.gather_available_resources",
            ) as mock_gather,
            patch(
                "ee.agenthub.eval_orchestrator.utils.build_input_summary",
                return_value="TRACE: test",
            ),
            patch("ee.agenthub.eval_orchestrator.EvalScout") as MockScout,
            patch("ee.agenthub.eval_orchestrator.EvalOrchestrator") as MockOrchestrator,
        ):
            mock_gather.return_value = _EMPTY_RESOURCES
            MockScout.return_value.run.return_value = dict(_SCOUT_BRIEF)
            MockOrchestrator.return_value.run.return_value = dict(_ORCHESTRATOR_OUTPUT)

            run_tool(
                "evaluate_with_agent",
                {
                    "source_id": str(trace.id),
                    "input_scope": "trace",
                    "criteria": "Check policy compliance",
                    "kb_id": str(knowledge_base.id),
                },
                tool_context,
            )

            mock_gather.assert_called_once_with(
                organization_id=str(tool_context.organization_id),
                eval_template_id=None,
                kb_id=str(knowledge_base.id),
                workspace=tool_context.workspace,
            )

    def test_eval_template_id_passed_to_gather_resources(self, tool_context, trace):
        with (
            patch(
                "ee.agenthub.eval_orchestrator.utils.gather_available_resources",
            ) as mock_gather,
            patch(
                "ee.agenthub.eval_orchestrator.utils.build_input_summary",
                return_value="TRACE: test",
            ),
            patch("ee.agenthub.eval_orchestrator.EvalScout") as MockScout,
            patch("ee.agenthub.eval_orchestrator.EvalOrchestrator") as MockOrchestrator,
        ):
            mock_gather.return_value = _EMPTY_RESOURCES
            MockScout.return_value.run.return_value = dict(_SCOUT_BRIEF)
            MockOrchestrator.return_value.run.return_value = dict(_ORCHESTRATOR_OUTPUT)

            run_tool(
                "evaluate_with_agent",
                {
                    "source_id": str(trace.id),
                    "input_scope": "trace",
                    "criteria": "Check helpfulness",
                    "eval_template_id": _FAKE_TEMPLATE_ID,
                },
                tool_context,
            )

            mock_gather.assert_called_once_with(
                organization_id=str(tool_context.organization_id),
                eval_template_id=_FAKE_TEMPLATE_ID,
                kb_id=None,
                workspace=tool_context.workspace,
            )

    def test_eval_config_carries_kb_and_template(
        self, tool_context, trace, knowledge_base, mock_orchestrator
    ):
        MockScout, MockOrchestrator = mock_orchestrator
        kb_id = str(knowledge_base.id)

        run_tool(
            "evaluate_with_agent",
            {
                "source_id": str(trace.id),
                "input_scope": "trace",
                "criteria": "Check accuracy",
                "kb_id": str(knowledge_base.id),
                "eval_template_id": _FAKE_TEMPLATE_ID,
            },
            tool_context,
        )

        _, kwargs = MockOrchestrator.call_args
        eval_config = kwargs.get("eval_config") or MockOrchestrator.call_args[0][0]
        assert eval_config.kb_id == str(knowledge_base.id)
        assert eval_config.eval_template_id == _FAKE_TEMPLATE_ID

    def test_kb_in_another_workspace_is_not_found(
        self, tool_context, mock_orchestrator
    ):
        MockScout, MockOrchestrator = mock_orchestrator
        other_workspace = Workspace.objects.create(
            name="Eval Other Workspace",
            organization=tool_context.organization,
            is_default=False,
            is_active=True,
            created_by=tool_context.user,
        )
        kb = _make_kb(tool_context, other_workspace, name="Other Policies")

        result = run_tool(
            "evaluate_with_agent",
            {
                "source_id": _FAKE_TRACE_ID,
                "input_scope": "trace",
                "criteria": "Check accuracy",
                "kb_id": str(kb.id),
            },
            tool_context,
        )

        assert result.is_error
        assert result.error_code == "NOT_FOUND"
        assert result.data is None
        assert "Other Policies" not in result.content
        MockScout.assert_not_called()
        MockOrchestrator.assert_not_called()

    @pytest.mark.parametrize("in_default_workspace", [False, True])
    def test_kb_of_another_organization_is_not_found(
        self, tool_context, mock_orchestrator, in_default_workspace
    ):
        MockScout, MockOrchestrator = mock_orchestrator
        assert tool_context.workspace.is_default
        other_organization = Organization.objects.create(name="Other Eval Org")
        other_workspace = None
        if in_default_workspace:
            other_workspace = Workspace.objects.create(
                name="Other Eval Default",
                organization=other_organization,
                is_default=True,
                is_active=True,
                created_by=tool_context.user,
            )
        kb = KnowledgeBaseFile.objects.create(
            name="Other Org Policies",
            organization=other_organization,
            workspace=other_workspace,
            created_by="Other User",
        )
        kb.refresh_from_db()
        assert kb.organization_id == other_organization.id
        assert kb.workspace == other_workspace

        result = run_tool(
            "evaluate_with_agent",
            {
                "source_id": _FAKE_TRACE_ID,
                "input_scope": "trace",
                "criteria": "Check accuracy",
                "kb_id": str(kb.id),
            },
            tool_context,
        )

        assert result.is_error
        assert result.error_code == "NOT_FOUND"
        assert result.data is None
        assert "Other Org Policies" not in result.content
        MockScout.assert_not_called()
        MockOrchestrator.assert_not_called()


# ---------------------------------------------------------------------------
# 5. Error propagation
# ---------------------------------------------------------------------------


class TestErrorHandling:
    pytestmark = pytest.mark.requires_ee

    def test_orchestrator_exception_surfaces_as_error(self, tool_context, trace):
        with (
            patch(
                "ee.agenthub.eval_orchestrator.utils.gather_available_resources",
                return_value=_EMPTY_RESOURCES,
            ),
            patch(
                "ee.agenthub.eval_orchestrator.utils.build_input_summary",
                return_value="TRACE: test",
            ),
            patch("ee.agenthub.eval_orchestrator.EvalScout") as MockScout,
            patch("ee.agenthub.eval_orchestrator.EvalOrchestrator") as MockOrchestrator,
        ):
            MockScout.return_value.run.return_value = dict(_SCOUT_BRIEF)
            MockOrchestrator.return_value.run.side_effect = RuntimeError("LLM timeout")

            result = run_tool(
                "evaluate_with_agent",
                {
                    "source_id": str(trace.id),
                    "input_scope": "trace",
                    "criteria": "Check helpfulness",
                },
                tool_context,
            )

            assert result.is_error
            MockOrchestrator.return_value.run.assert_called_once()
            assert "LLM timeout" in result.content

    def test_build_summary_failure_does_not_crash(self, tool_context, trace):
        """build_input_summary failure (e.g. object not found) should not crash the tool."""
        with (
            patch(
                "ee.agenthub.eval_orchestrator.utils.gather_available_resources",
                return_value=_EMPTY_RESOURCES,
            ),
            patch(
                "ee.agenthub.eval_orchestrator.utils.build_input_summary",
                # utils already swallows exceptions and returns a fallback string,
                # but we simulate the fallback string here
                return_value="[Summary unavailable for trace id=fake: DoesNotExist]",
            ),
            patch("ee.agenthub.eval_orchestrator.EvalScout") as MockScout,
            patch("ee.agenthub.eval_orchestrator.EvalOrchestrator") as MockOrchestrator,
        ):
            MockScout.return_value.run.return_value = dict(_SCOUT_BRIEF)
            MockOrchestrator.return_value.run.return_value = dict(_ORCHESTRATOR_OUTPUT)

            result = run_tool(
                "evaluate_with_agent",
                {
                    "source_id": str(trace.id),
                    "input_scope": "trace",
                    "criteria": "Check helpfulness",
                },
                tool_context,
            )

            # Tool should still complete — scout gets the fallback summary string
            assert not result.is_error
            scout_call_args = MockScout.return_value.run.call_args
            summary_passed = (
                scout_call_args[1].get("input_summary") or scout_call_args[0][1]
            )
            assert "unavailable" in summary_passed
