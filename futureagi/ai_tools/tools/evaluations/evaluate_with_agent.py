from typing import Any, Optional

import structlog
from django.conf import settings
from django.utils import timezone
from pydantic import BaseModel as PydanticBaseModel

from evaluations.usage_step import single_run_event_id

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
    choices: list[str] | None = Field(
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
        request_workspace_filter,
        scoped_dataset_queryset,
    )
    from tfc.utils.base_viewset import workspace_read_allowed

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

        if not workspace_read_allowed(context, organization):
            return False

        try:
            if queryset.filter(
                request_workspace_filter(context, field_name="project__workspace"),
                id=source_id,
                project__organization=organization,
                project__deleted=False,
            ).exists():
                return True
        except (ValidationError, ValueError):
            pass

        from ee.agenthub.eval_orchestrator.utils import ch_source_exists

        return ch_source_exists(
            scope,
            source_id,
            organization_id=str(organization.id),
            workspace=context.workspace,
        )
    except (ValidationError, ValueError):
        return False


def eval_template_visible_to_context(
    eval_template_id: str, context: ToolContext
) -> bool:
    """Return whether the caller's organization and workspace can use a template.

    System templates (with no organization) are visible to every authenticated
    organization; organization-owned templates follow the caller's workspace
    scope. Malformed ids, deleted templates, and contexts without an
    organization are treated as not visible.
    """
    from uuid import UUID

    from django.db.models import Q

    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate
    from model_hub.utils.workspace_scope import workspace_filter
    from tfc.utils.base_viewset import no_workspace_q

    organization = context.organization
    if organization is None:
        return False

    try:
        template_uuid = UUID(str(eval_template_id))
    except (TypeError, ValueError):
        return False

    ws_q = (
        workspace_filter(context.workspace)
        if context.workspace is not None
        else no_workspace_q(context)
    )
    org_scope = Q(organization=organization) & ws_q
    return bool(
        EvalTemplate.no_workspace_objects.filter(
            Q(owner=OwnerChoices.SYSTEM.value, organization__isnull=True) | org_scope,
            id=template_uuid,
            deleted=False,
        ).exists()
    )


def _estimated_run_cost_usd() -> float:
    """Price a full-length run before the scout has chosen a strategy."""
    from agentic_eval.core.utils.model_config import ModelConfigs
    from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
    from ee.agenthub.eval_orchestrator import EvalOrchestrator

    turns = EvalOrchestrator.MAX_TURNS + 2  # Include both forced-submission calls.
    # (Model, calls, input tokens/call, output tokens/call). Allow for a short
    # scout brief, accumulated tool history on every turn and large-model judges.
    # Formalization has no separate cap: budget one per turn in addition to all
    # judges. These token allowances are estimates, not enforced limits.
    steps = (
        (ModelConfigs.TURING_FLASH, 1, 4_000, 2_000),
        (ModelConfigs.TURING_SMALL, turns, 16_000, 16_000),
        (ModelConfigs.TURING_FLASH, turns, 8_000, 2_000),
        (ModelConfigs.TURING_LARGE, EvalOrchestrator.MAX_EVAL_CALLS, 16_000, 4_000),
    )
    cost_usd = 0.0
    for model, calls, prompt, completion in steps:
        tokens = {
            "prompt_tokens": calls * prompt,
            "completion_tokens": calls * completion,
        }
        cost_usd += float(calculate_total_cost(model.model_name, tokens)["total_cost"])
    return cost_usd


def _usage_refusal(context: ToolContext) -> ToolResult | None:
    """Check the cap and pause budgets against estimated credits; reserve nothing."""
    org_id = str(context.organization_id)
    try:
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.services.budgets import with_pause_budgets
        from ee.usage.services.config import BillingConfig
        from ee.usage.services.metering import check_usage
        from ee.usage.services.plan_credits import billed_credits
    except ImportError:
        logger.warning(
            "evaluate_with_agent_billing_unavailable", org_id=org_id, phase="check"
        )
        return None

    try:
        cost_usd = _estimated_run_cost_usd()
        # What the organization's plan is billed for that cost.
        amount = billed_credits(
            org_id,
            BillingConfig.get().calculate_ai_credits(cost_usd),
            BillingEventType.FALCON_AI_CHAT.value,
            {"raw_cost_usd": cost_usd},
        )
        check = check_usage(org_id, BillingEventType.FALCON_AI_CHAT, amount=amount)
        check = with_pause_budgets(org_id, check, amount)
    except Exception:  # noqa: BLE001 - billing's Redis or config; fail closed
        logger.exception("evaluate_with_agent_usage_check_failed", org_id=org_id)
        return ToolResult.error(
            "AI credits could not be checked, so the evaluation did not run. "
            "Try again shortly.",
            error_code="USAGE_CHECK_UNAVAILABLE",
        )
    if check.allowed:
        return None
    return ToolResult.error(
        check.reason or "Usage limit exceeded",
        error_code=check.error_code or "USAGE_LIMIT_EXCEEDED",
    )


def _billable_usage(source: Any) -> list[dict]:
    """``source.billable_usage()``: per-model token counts, or none."""
    try:
        entries = source.billable_usage()
    except Exception:  # noqa: BLE001 - must not hide the run's own error
        logger.exception("evaluate_with_agent_usage_read_failed")
        return []
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _charge_ai_credits(
    context: ToolContext, params: EvaluateWithAgentInput, usage: list[dict]
) -> None:
    """Charge the organization AI credits for the evaluation's model calls.

    Priced the way a Falcon chat turn is: each model's tokens at that
    model's price, then billing's markup, under the same event type. One
    event per tool call. Never raises: a metering failure must not fail
    the evaluation.
    """
    if not usage:
        return
    org_id = str(context.organization_id)
    try:
        from agentic_eval.core_evals.fi_utils.token_count_helper import (
            calculate_total_cost,
        )
        from agentic_eval.core_evals.run_prompt.model_pricing import (
            platform_price_instant,
        )
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.config import BillingConfig
        from ee.usage.services.emitter import emit
    except ImportError:
        logger.warning(
            "evaluate_with_agent_billing_unavailable", org_id=org_id, phase="charge"
        )
        return

    try:
        # One read of the clock: the tokens are priced at the instant the
        # event is dated with, so the two cannot fall either side of a price
        # change.
        charged_at = timezone.now()
        priced_at = platform_price_instant(charged_at)
        cost_usd = 0.0
        prompt_tokens = 0
        completion_tokens = 0
        total_tokens = 0
        models: list[str] = []
        pricing_sources: list[str] = []
        for entry in usage:
            model = str(entry.get("model") or "")
            tokens = {
                "prompt_tokens": int(entry.get("prompt_tokens") or 0),
                "completion_tokens": int(entry.get("completion_tokens") or 0),
            }
            cost = calculate_total_cost(model, tokens, at=priced_at)
            cost_usd += float(cost.get("total_cost") or 0)
            prompt_tokens += tokens["prompt_tokens"]
            completion_tokens += tokens["completion_tokens"]
            total_tokens += entry["total_tokens"]
            if model and model not in models:
                models.append(model)
            pricing_source = str(cost.get("pricing_source") or "")
            if pricing_source and pricing_source not in pricing_sources:
                pricing_sources.append(pricing_source)
        # With reported tokens, let billing apply its minimum even at zero cost.
        if not total_tokens:
            return
        credits = BillingConfig.get().calculate_ai_credits(cost_usd)
        emit(
            UsageEvent(
                event_id=single_run_event_id(),
                org_id=org_id,
                event_type=BillingEventType.FALCON_AI_CHAT,
                amount=credits,
                timestamp=charged_at,
                properties={
                    "source": "evaluate_with_agent",
                    "source_id": params.source_id,
                    "workspace_id": str(
                        getattr(getattr(context, "workspace", None), "id", None) or ""
                    ),
                    "input_scope": params.input_scope,
                    "model_used": ",".join(models),
                    "input_tokens": prompt_tokens,
                    "output_tokens": completion_tokens,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                    "raw_cost_usd": str(cost_usd),
                    "pricing_source": ",".join(pricing_sources),
                },
            )
        )
    except Exception:  # noqa: BLE001 - metering must not fail the evaluation
        logger.exception("evaluate_with_agent_usage_emit_failed", org_id=org_id)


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
        if params.eval_template_id:
            if not eval_template_visible_to_context(params.eval_template_id, context):
                return ToolResult.not_found("Eval template", params.eval_template_id)

        knowledge_text = ""
        if params.kb_id:
            # Before any model, so that an unusable knowledge base costs nothing.
            from agentic_eval.core_evals.fi_utils.exceptions import (
                KnowledgeBaseNotReadError,
            )
            from evaluations.engine.knowledge import RunKnowledge, passages_for_judge

            knowledge = RunKnowledge(
                [params.kb_id],
                str(context.organization_id),
                str(context.workspace.id) if context.workspace is not None else None,
                params.criteria,
                organization_wide=context.workspace is None,
            )
            try:
                knowledge.open()
                knowledge_text = passages_for_judge(knowledge.first_passages({}))
            except KnowledgeBaseNotReadError as error:
                return ToolResult.error(
                    error.told, error_code="KNOWLEDGE_BASE_NOT_READ"
                )

        # The scout and the orchestrator call managed models that the
        # organization pays for in AI credits: check before the first call.
        refusal = _usage_refusal(context)
        if refusal is not None:
            return refusal

        # Tokens each model call used, charged once when the run ends,
        # whether it finished or failed part way.
        usage: list[dict] = []
        try:
            from tfc.middleware.workspace_context import restored_workspace_context

            # Gather external resources (KB, feedback examples, MCP tools)
            workspace_id: str | None = None
            if context.workspace is not None:
                workspace_id = str(context.workspace.id)
            with restored_workspace_context(
                workspace=context.workspace,
                organization=context.organization,
            ):
                available_resources = gather_available_resources(
                    organization_id=str(context.organization_id),
                    eval_template_id=params.eval_template_id,
                    kb_id=params.kb_id,
                    user=context.user,
                    workspace=context.workspace,
                    workspace_id=workspace_id,
                    workspace_is_default=bool(
                        context.workspace is not None and context.workspace.is_default
                    ),
                )

            # Build a lightweight input summary for the Scout pre-pass
            input_summary = build_input_summary(
                params.input_scope,
                params.source_id,
                organization_id=str(context.organization_id),
                workspace=context.workspace,
            )

            # Scout: cheap pre-pass to determine evaluation strategy
            scout = EvalScout()
            try:
                scout_brief = scout.run(
                    criteria=params.criteria,
                    input_summary=input_summary,
                    available_resources=available_resources,
                )
            finally:
                usage.extend(_billable_usage(scout))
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
                knowledge_text=knowledge_text,
                available_resources=available_resources,
                organization_id=str(context.organization_id),
                workspace=context.workspace,
                user=context.user,
            )

            # Run the orchestrator (agentic loop)
            orchestrator = EvalOrchestrator(
                eval_config=eval_config, scout_brief=scout_brief
            )
            try:
                output = orchestrator.run()
            finally:
                usage.extend(_billable_usage(orchestrator))
        finally:
            _charge_ai_credits(context, params, usage)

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
