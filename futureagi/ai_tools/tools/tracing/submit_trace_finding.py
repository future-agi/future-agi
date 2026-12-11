from typing import Optional
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import key_value_block, section
from ai_tools.registry import register_tool
from ai_tools.tools.tracing._scope import project_scope_q, write_refusal


class SubmitTraceFindingInput(PydanticBaseModel):
    trace_id: UUID = Field(description="The UUID of the trace this finding belongs to")
    category: str = Field(
        description=(
            "Full taxonomy path, e.g., "
            "'Thinking & Response Issues > Hallucination Errors > Hallucinated Content'"
        ),
    )
    location_spans: list[str] = Field(
        description="List of span IDs where the error was found",
    )
    evidence_snippets: list[str] = Field(
        description="Verbatim quotes from span data that prove the error exists",
    )
    description: str = Field(
        description="Clear description of what went wrong",
    )
    impact: str = Field(
        description="Error impact level: HIGH, MEDIUM, or LOW",
    )
    root_causes: list[str] = Field(
        description="Root cause(s) — why this error happened",
    )
    recommendation: str = Field(
        description="How to fix this error",
    )
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        description="Confidence level (0.0-1.0). Must be >= 0.7 to be accepted.",
    )
    urgency_to_fix: str = Field(
        default="HIGH",
        description="Urgency: IMMEDIATE, HIGH, MEDIUM, or LOW",
    )
    immediate_fix: Optional[str] = Field(
        default=None,
        description="Quick fix suggestion if applicable",
    )
    trace_impact: Optional[str] = Field(
        default=None,
        description="How this error affects the overall trace execution",
    )
    analysis_id: Optional[UUID] = Field(
        default=None,
        description=(
            "The analysis_id returned by a previous submit_trace_finding call "
            "for this same trace. Pass this to add findings to the same analysis "
            "session. If omitted, a new analysis record is created."
        ),
    )


@register_tool
class SubmitTraceFindingTool(BaseTool):
    name = "submit_trace_finding"
    description = (
        "Submits a detected error finding for a trace. Each call persists one "
        "error to the database immediately. Requires verbatim evidence quotes "
        "from span data and confidence >= 0.7. The first call for a trace creates "
        "a new analysis — pass the returned analysis_id to subsequent calls to "
        "group findings together."
    )
    category = "error_feed"
    # Saves a finding on a trace in the caller's project; nothing leaves the
    # workspace. It follows read_trace_span in the same turn in the
    # analyze-trace-errors skill.
    is_read_only = False
    allowed_after_stored_content = True
    input_model = SubmitTraceFindingInput

    def execute(
        self, params: SubmitTraceFindingInput, context: ToolContext
    ) -> ToolResult:
        from django.db import transaction

        from tracer.models.trace import Trace
        from tracer.models.trace_error_analysis import (
            TraceErrorAnalysis,
            TraceErrorDetail,
        )

        # Validate confidence threshold
        if params.confidence < 0.7:
            return ToolResult(
                content=section(
                    "Finding Rejected",
                    f"Confidence {params.confidence:.2f} is below the 0.7 threshold. "
                    "Only submit findings you are confident about.",
                ),
                data={"status": "rejected", "reason": "confidence_too_low"},
                is_error=True,
                error_code="VALIDATION_ERROR",
            )

        # Validate impact
        impact_upper = params.impact.upper()
        if impact_upper not in ("HIGH", "MEDIUM", "LOW"):
            return ToolResult.validation_error(
                f"Invalid impact '{params.impact}'. Must be HIGH, MEDIUM, or LOW."
            )

        # Verify trace access: the trace's project must be in the caller's
        # organization and workspace; a trace outside them answers like an
        # unknown id.
        try:
            trace = Trace.objects.select_related("project").get(
                project_scope_q(context), id=params.trace_id
            )
        except Trace.DoesNotExist:
            return ToolResult.not_found("Trace", str(params.trace_id))

        # Reading the trace is enough to find it; storing a finding needs
        # write access to the caller's workspace.
        refusal = write_refusal(context)
        if refusal is not None:
            return refusal

        with transaction.atomic():
            analysis = None

            # If analysis_id provided, reuse that specific analysis
            if params.analysis_id:
                try:
                    analysis = TraceErrorAnalysis.objects.get(
                        id=params.analysis_id,
                        trace=trace,
                        project=trace.project,
                    )
                except TraceErrorAnalysis.DoesNotExist:
                    # Invalid analysis_id — create a new one
                    analysis = None

            # Create a new analysis record (same as the old agent did)
            if analysis is None:
                analysis = TraceErrorAnalysis.objects.create(
                    trace=trace,
                    project=trace.project,
                    overall_score=None,
                    total_errors=0,
                    high_impact_errors=0,
                    medium_impact_errors=0,
                    low_impact_errors=0,
                    recommended_priority="LOW",
                    agent_version="falcon-skill-1.0",
                )

            # Generate error_id based on existing count in THIS analysis
            existing_count = TraceErrorDetail.objects.filter(analysis=analysis).count()
            error_id = f"E{existing_count + 1:03d}"

            # Create the error detail
            TraceErrorDetail.objects.create(
                analysis=analysis,
                error_id=error_id,
                category=params.category,
                impact=impact_upper,
                urgency_to_fix=params.urgency_to_fix.upper(),
                location_spans=params.location_spans,
                evidence_snippets=params.evidence_snippets,
                description=params.description,
                root_causes=params.root_causes,
                recommendation=params.recommendation,
                immediate_fix=params.immediate_fix,
                trace_impact=params.trace_impact,
                trace_assessment=None,
                memory_enhanced=False,
            )

            # Update analysis counters
            analysis.total_errors = existing_count + 1
            impact_field = {
                "HIGH": "high_impact_errors",
                "MEDIUM": "medium_impact_errors",
                "LOW": "low_impact_errors",
            }.get(impact_upper)
            if impact_field:
                setattr(analysis, impact_field, getattr(analysis, impact_field) + 1)

            # Update priority based on highest impact seen
            if impact_upper == "HIGH":
                analysis.recommended_priority = "HIGH"
            elif impact_upper == "MEDIUM" and analysis.recommended_priority == "LOW":
                analysis.recommended_priority = "MEDIUM"

            analysis.save(
                update_fields=[
                    "total_errors",
                    "high_impact_errors",
                    "medium_impact_errors",
                    "low_impact_errors",
                    "recommended_priority",
                ]
            )

        # Format response
        info = key_value_block(
            [
                ("Status", "Accepted"),
                ("Error ID", error_id),
                ("Analysis ID", f"`{analysis.id}`"),
                ("Category", params.category),
                ("Impact", impact_upper),
                ("Trace", f"`{params.trace_id}`"),
                ("Total Errors So Far", str(analysis.total_errors)),
            ]
        )

        return ToolResult(
            content=section("Finding Submitted", info),
            data={
                "status": "accepted",
                "error_id": error_id,
                "analysis_id": str(analysis.id),
                "total_errors": analysis.total_errors,
            },
        )
