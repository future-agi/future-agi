from dataclasses import dataclass
from typing import Optional

# The ApplicationError type fetch_trace_data fails with when the trace root's
# full content could not be read: not retried, recorded as a failed analysis.
CONTENT_UNAVAILABLE_ERROR_TYPE = "TrajectoryContentUnavailable"


@dataclass
class ImagineAnalysisInput:
    """Input for a single widget analysis workflow."""

    analysis_id: str  # ImagineAnalysis PK
    trace_id: str  # trace to analyze
    org_id: str  # organization for DB access
    prompt: str  # analysis prompt from the widget
    # Project of the saved view; the trace is read only inside it. Empty for
    # runs started before the field existed, which then read no trace.
    project_id: str = ""


@dataclass
class ImagineAnalysisOutput:
    """Output from analysis workflow."""

    content: str  # markdown analysis result


@dataclass
class FetchTraceInput:
    trace_id: str
    org_id: str
    project_id: str = ""  # saved view's project; empty matches no trace


@dataclass
class RunAnalysisInput:
    prompt: str
    trace_context: str  # formatted trace data for LLM
    org_id: str  # organization for capability gating
    analysis_id: str = ""  # ImagineAnalysis PK for usage idempotency


@dataclass
class SaveResultInput:
    analysis_id: str
    content: str
    status: str = "completed"
    error: Optional[str] = None
