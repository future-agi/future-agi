from typing import Any, List, Optional

import structlog
from django.conf import settings
from pydantic import BaseModel as PydanticBaseModel

logger = structlog.get_logger(__name__)
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import register_tool


class EvaluateWithAgentInput(PydanticBaseModel):
    source_id: str = Field(
        description="ID of the span, trace, session, dataset row, or cell to evaluate"
    )
    input_scope: str = Field(
        description=(
            "Type of the item to evaluate. "
            "Must be one of: 'span', 'trace', 'session', 'dataset_row', 'cell'"
        )
    )
    criteria: str = Field(
        description=(
            "Evaluation criteria or question. "
            "Can be vague (e.g. 'Is the response helpful?') or detailed "
            "(e.g. 'Rate whether the assistant followed the user instructions on a scale from 0 to 1'). "
            "The agent will formalize vague criteria automatically."
        )
    )
    choices: Optional[List[str]] = Field(
        default=None,
        description=(
            "Labels for the evaluation result. "
            "Omit (or pass null) for numeric scoring mode (returns 0.0–1.0). "
            "Pass a list like ['Passed', 'Failed'] or ['Good', 'Acceptable', 'Poor'] for categorical evaluation."
        ),
    )
    eval_template_id: Optional[str] = Field(
        default=None,
        description=(
            "UUID of an existing eval template to associate with this evaluation. "
            "When provided, enables few-shot examples from past human feedback."
        ),
    )
    kb_id: Optional[str] = Field(
        default=None,
        description=(
            "UUID of a knowledge base to consult during evaluation. "
            "Useful when criteria reference domain-specific standards or policies."
        ),
    )


def _source_is_visible(scope: str, source_id: str, context: ToolContext) -> bool:
    """Return whether the caller's organization and workspace can read a source.

    Dataset rows and cells are reached through their dataset; spans, traces
    and sessions through their project. Unknown scopes and malformed ids are
    treated as not visible.
    """
    from django.core.exceptions import ValidationError

    from model_hub.utils.workspace_scope import (
        scoped_dataset_queryset,
        workspace_filter,
    )

    organization = context.organization
    if organization is None:
        return False

    try:
        if scope in ("dataset_row", "cell"):
            from model_hub.models.develop_dataset import Cell, Row

            datasets = scoped_dataset_queryset(context)
            if scope == "dataset_row":
                rows = Row.no_workspace_objects.filter(dataset__in=datasets)
                return bool(rows.filter(id=source_id).exists())
            cells = Cell.no_workspace_objects.filter(
                row__dataset__in=datasets,
                row__deleted=False,
            )
            return bool(cells.filter(id=source_id).exists())

        queryset: Any
        if scope == "span":
            from tracer.models.observation_span import ObservationSpan

            queryset = ObservationSpan.no_workspace_objects.all()
        elif scope == "trace":
            from tracer.models.trace import Trace

            queryset = Trace.no_workspace_objects.all()
        elif scope == "session":
            from tracer.models.trace_session import TraceSession

            queryset = TraceSession.no_workspace_objects.all()
        else:
            return False

        return bool(
            queryset.filter(
                workspace_filter(context.workspace, field_name="project__workspace"),
                id=source_id,
                project__organization=organization,
                project__deleted=False,
            ).exists()
        )
    except (ValidationError, ValueError):
        return False


@register_tool
class EvaluateWithAgentTool(BaseTool):
    name = "evaluate_with_agent"
    description = (
        "Evaluate a span, trace, session, dataset row, or cell against custom criteria "
        "using an AI evaluation agent. "
        "Use this when asked to evaluate, judge, assess, or score a specific item. "
        "The agent intelligently inspects the data, formalizes vague criteria, optionally "
        "consults a knowledge base or past feedback, and produces a result with a confidence "
        "score and a detailed explanation. "
        "Supports both numeric scoring (0.0–1.0) and categorical labels (e.g. Passed/Failed)."
    )
    category = "evaluations"
    input_model = EvaluateWithAgentInput

    _VALID_SCOPES = {"span", "trace", "session", "dataset_row", "cell"}

    def execute(
        self, params: EvaluateWithAgentInput, context: ToolContext
    ) -> ToolResult:
        from tfc.ee_gating import EEFeature, check_ee_feature

        try:
            check_ee_feature(
                EEFeature.AGENTIC_EVAL, org_id=str(context.organization_id)
            )
        except Exception as e:
            from tfc.ee_gating import FeatureUnavailable

            if isinstance(e, FeatureUnavailable):
                return ToolResult.feature_unavailable(e.feature)
            raise

        try:
            from ee.agenthub.eval_orchestrator import (
                EvalConfig,
                EvalOrchestrator,
                EvalScout,
            )
            from ee.agenthub.eval_orchestrator.utils import (
                build_input_summary,
                gather_available_resources,
            )
        except ImportError:
            if settings.DEBUG:
                logger.warning(
                    "Could not import ee.agenthub.eval_orchestrator", exc_info=True
                )
            return ToolResult.feature_unavailable(EEFeature.AGENTIC_EVAL.value)

        if params.input_scope not in self._VALID_SCOPES:
            return ToolResult.validation_error(
                f"Invalid input_scope '{params.input_scope}'. "
                f"Must be one of: {', '.join(sorted(self._VALID_SCOPES))}"
            )

        # Refuse sources outside the caller's organization and workspace
        # before any of their content is read or sent to a model.
        if not _source_is_visible(params.input_scope, params.source_id, context):
            return ToolResult.not_found(
                params.input_scope.replace("_", " ").title(), params.source_id
            )
        if params.kb_id:
            from ai_tools.tools.web.kb_search import kb_visible_to_context

            if not kb_visible_to_context(params.kb_id, context):
                return ToolResult.not_found("Knowledge base", params.kb_id)

        # Gather external resources (KB, feedback examples, MCP tools)
        available_resources = gather_available_resources(
            organization_id=str(context.organization_id),
            eval_template_id=params.eval_template_id,
            kb_id=params.kb_id,
        )

        # Build a lightweight input summary for the Scout pre-pass
        input_summary = build_input_summary(params.input_scope, params.source_id)

        # Scout: cheap pre-pass to determine evaluation strategy
        scout = EvalScout()
        scout_brief = scout.run(
            criteria=params.criteria,
            input_summary=input_summary,
            available_resources=available_resources,
        )
        # Orchestrator expects available_resources embedded in the brief
        scout_brief["available_resources"] = available_resources

        # Build eval config
        eval_config = EvalConfig(
            criteria=params.criteria,
            input_scope=params.input_scope,
            source_id=params.source_id,
            choices=params.choices,
            eval_template_id=params.eval_template_id,
            kb_id=params.kb_id,
            available_resources=available_resources,
            organization_id=str(context.organization_id),
            workspace=context.workspace,
        )

        # Run the orchestrator (agentic loop)
        orchestrator = EvalOrchestrator(
            eval_config=eval_config, scout_brief=scout_brief
        )
        output = orchestrator.run()

        return self._format_result(output, params)

    def _format_result(
        self, output: dict, params: EvaluateWithAgentInput
    ) -> ToolResult:
        eval_result = output.get("result", {})
        score = eval_result.get("result", "N/A")
        confidence = eval_result.get("confidence", 0)
        explanation = eval_result.get("explanation", "")

        token_usage = output.get("token_usage", {})
        total_tokens = token_usage.get("total", {}).get("total_tokens", 0)
        resources_used = output.get("resources_used", [])

        scope_label = params.input_scope.replace("_", " ").title()

        lines = [
            "## Evaluation Result",
            "",
            f"**{scope_label} ID**: `{params.source_id}`",
            f"**Criteria**: {params.criteria}",
            "",
            "### Verdict",
            f"**Result**: {score}",
            f"**Confidence**: {confidence:.0%}",
            "",
            "### Explanation",
            explanation,
            "",
            "### Metadata",
            f"- Model: {output.get('model_used', 'unknown')}",
            f"- Orchestrator turns: {output.get('orchestrator_turns', 0)}",
            f"- Eval calls: {output.get('eval_calls', 0)}",
            f"- Resources used: {', '.join(resources_used) if resources_used else 'none'}",
        ]
        if total_tokens:
            lines.append(f"- Total tokens: {total_tokens:,}")

        return ToolResult(
            content="\n".join(lines),
            data={
                "result": score,
                "confidence": confidence,
                "explanation": explanation,
                "model_used": output.get("model_used"),
                "orchestrator_turns": output.get("orchestrator_turns"),
                "eval_calls": output.get("eval_calls"),
                "resources_used": resources_used,
                "token_usage": token_usage,
            },
        )
