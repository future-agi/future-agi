"""Typed result containers for the cluster RCA agent.

No raw dicts at function boundaries — dataclasses everywhere.
"""

from dataclasses import asdict, dataclass, field
from typing import Any, Optional, Self, TypedDict

from ee.agenthub.cluster_rca.constants import Confidence, FindingType


class CountBucket(TypedDict):
    """One ``{key, count}`` row from a selector aggregate (group-by rollup).

    The typed contract crossing the selector→agent boundary: a key rename is a
    type error, not a silent ``KeyError`` at read time. ``key`` is nullable — a
    group-by over a nullable column (e.g. an eval-config name) yields a ``None``
    bucket.
    """

    key: str | None
    count: int


@dataclass
class ClusterFinding:
    """A single observation the agent surfaced during investigation.

    Multiple findings can accumulate per run — distinct failure modes, evidence
    pointers, behavioral deltas. The synthesis ties them together.
    """

    finding_type: FindingType
    title: str
    description: str
    confidence: Confidence
    evidence_trace_ids: list[str] = field(default_factory=list)
    evidence_span_ids: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


@dataclass
class ClusterSynthesis:
    """The terminal output — 2-sentence synthesis + 1-sentence fix.

    Written by the agent via the submit_synthesis terminal tool, which ends the
    investigation loop.
    """

    synthesis: str  # 2 sentences: what's broken
    fix: str  # 1 sentence: what to do
    confidence: Confidence
    evidence_trace_ids: list[str] = field(default_factory=list)
    # 2-3 grounded follow-up questions for the Analyze tab's "Try asking" set.
    suggested_questions: list[str] = field(default_factory=list)


@dataclass
class ClusterAnalysisResult:
    """Full output of a ClusterAnalysisAgent.run() invocation."""

    cluster_id: str
    synthesis: Optional[ClusterSynthesis] = None
    findings: list[ClusterFinding] = field(default_factory=list)
    turn_count: int = 0
    terminated_reason: str = (
        ""
        # What the result carries, by exit: "synthesis_submitted" (the model
        # concluded), "stopped" (an explicit user Stop, no synthesis),
        # "synthesis_forced" (a loop exit it was salvaged from, by far the
        # most common being a plain "stop"), "error", "workspace_unavailable"
        # (the caller's workspace check refused a tool call or the forced
        # synthesis; nothing is written and the bridge persists nothing). The
        # exits "stop", "max_turns", "cost_ceiling" and "converged" become
        # "synthesis_forced" when a synthesis was salvaged, and stay as they
        # are when it was not; "error" stays "error" either way.
    )
    error: Optional[str] = None
    cost_usd: float = 0.0
    # True only when the investigation itself ended on the model's own
    # submit_synthesis. A synthesis salvaged after a resource exit leaves
    # this False, because the run did not get to finish on its own terms.
    investigation_complete: bool = False
    # True only when the synthesis is the deterministic last-resort text from
    # ``_fallback_synthesis`` — the text that restates the evidence without
    # concluding it. This, not ``investigation_complete``, is what the
    # persist gate refuses: a model-authored synthesis is a conclusion even
    # when a budget pushed the model to write it.
    synthesis_is_last_resort: bool = False


# --- Agent event contract ----------------------------------------------------
# The agent emits a fixed set of ``(event_type, payload)`` callbacks to its
# caller (the Falcon bridge or a CLI harness). Each event below is a frozen
# dataclass whose fields are the exact ``payload`` dict produced via
# ``asdict(self)`` (excluding the ``EVENT_TYPE`` discriminator). Constructing
# these at the agent's emit sites keeps the agent→bridge boundary typed and
# lets contract tests pin every field consumed downstream.


@dataclass(frozen=True)
class _AgentEvent:
    """Base for ``ClusterAnalysisAgent.on_event`` payloads.

    Subclasses set ``EVENT_TYPE`` and declare the exact payload fields.
    """

    EVENT_TYPE: str = field(init=False, default="")

    def to_payload(self) -> dict[str, Any]:
        """Render the payload dict derived from this event's fields."""
        return {k: v for k, v in asdict(self).items() if k != "EVENT_TYPE"}


@dataclass(frozen=True)
class AgentStatusEvent(_AgentEvent):
    """Lightweight setup progress ping before the first LLM turn."""

    phase: str
    detail: str
    EVENT_TYPE: str = field(init=False, default="status")


@dataclass(frozen=True)
class AgentReasoningEvent(_AgentEvent):
    """Per-turn model thinking and/or verbalized content."""

    turn: int
    reasoning: str | None = None
    content: str | None = None
    EVENT_TYPE: str = field(init=False, default="reasoning")


@dataclass(frozen=True)
class AgentToolCallEvent(_AgentEvent):
    """Emitted before a tool runs; returning ``False`` declines the step."""

    tool: str
    args: dict[str, Any]
    turn: int
    EVENT_TYPE: str = field(init=False, default="tool_call")


@dataclass(frozen=True)
class AgentToolResultEvent(_AgentEvent):
    """Emitted after a tool call finishes with its handler return value."""

    tool: str
    result: Any
    turn: int
    EVENT_TYPE: str = field(init=False, default="tool_result")

    def to_payload(self) -> dict:
        """Keep ``result`` uncopied so downstream consumers see the bare dict."""
        return {"tool": self.tool, "result": self.result, "turn": self.turn}


@dataclass(frozen=True)
class AgentFindingEvent(_AgentEvent):
    """Emitted when ``submit_finding`` records a cluster observation."""

    finding_id: str
    finding_type: FindingType
    title: str
    description: str
    confidence: Confidence
    evidence_trace_ids: list[str] = field(default_factory=list)
    evidence_span_ids: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    EVENT_TYPE: str = field(init=False, default="finding")

    @classmethod
    def from_finding(cls, finding_id: str, finding: ClusterFinding) -> Self:
        """Build an event from a recorded ``ClusterFinding``."""
        return cls(
            finding_id=finding_id,
            finding_type=finding.finding_type,
            title=finding.title,
            description=finding.description,
            confidence=finding.confidence,
            evidence_trace_ids=list(finding.evidence_trace_ids),
            evidence_span_ids=list(finding.evidence_span_ids),
            metadata=dict(finding.metadata),
        )


@dataclass(frozen=True)
class AgentSynthesisEvent(_AgentEvent):
    """Emitted when a terminal or fallback synthesis is produced."""

    synthesis: str
    fix: str
    confidence: Confidence
    evidence_trace_ids: list[str] = field(default_factory=list)
    suggested_questions: list[str] = field(default_factory=list)
    EVENT_TYPE: str = field(init=False, default="synthesis")

    @classmethod
    def from_synthesis(cls, synthesis: ClusterSynthesis) -> Self:
        """Build an event from a ``ClusterSynthesis``."""
        return cls(
            synthesis=synthesis.synthesis,
            fix=synthesis.fix,
            confidence=synthesis.confidence,
            evidence_trace_ids=list(synthesis.evidence_trace_ids),
            suggested_questions=list(synthesis.suggested_questions),
        )


@dataclass(frozen=True)
class AgentDoneEvent(_AgentEvent):
    """Emitted once when ``ClusterAnalysisAgent.run()`` finishes."""

    turn_count: int
    terminated_reason: str
    error: str | None = None
    finding_count: int = 0
    has_synthesis: bool = False
    EVENT_TYPE: str = field(init=False, default="done")


@dataclass(frozen=True)
class AgentErrorEvent(_AgentEvent):
    """Emitted when an investigation turn raises an unhandled error."""

    message: str
    turn: int
    EVENT_TYPE: str = field(init=False, default="error")


AgentEvent = (
    AgentStatusEvent
    | AgentReasoningEvent
    | AgentToolCallEvent
    | AgentToolResultEvent
    | AgentFindingEvent
    | AgentSynthesisEvent
    | AgentDoneEvent
    | AgentErrorEvent
)

AGENT_EVENT_TYPES: tuple[type[_AgentEvent], ...] = (
    AgentStatusEvent,
    AgentReasoningEvent,
    AgentToolCallEvent,
    AgentToolResultEvent,
    AgentFindingEvent,
    AgentSynthesisEvent,
    AgentDoneEvent,
    AgentErrorEvent,
)


# --- WebSocket event contract --------------------------------------------------
# §10 of the contract: the bridge streams a fixed set of frames to the Analyze
# tab over Falcon's socket. The wire shape is always ``{"type": <str>, "data":
# {...}}``. Each frame below is a frozen dataclass whose fields are exactly the
# ``data`` payload; ``to_frame()`` renders the full envelope. Constructing these
# at the bridge's emit sites (instead of hand-rolled dicts) makes the contract a
# single source of truth the FE and a contract test can both pin.


@dataclass(frozen=True)
class _WsEvent:
    """Base for streamed WS frames. Subclasses set ``TYPE`` and add data fields."""

    TYPE: str = field(init=False, default="")

    def to_frame(self) -> dict:
        """Render the ``{"type", "data"}`` envelope sent over the socket."""
        data = {k: v for k, v in asdict(self).items() if k != "TYPE"}
        return {"type": self.TYPE, "data": data}


@dataclass(frozen=True)
class RcaStatusEvent(_WsEvent):
    """Lightweight pre-LLM progress ping (not persisted to the trail)."""

    message_id: str
    phase: Optional[str] = None
    detail: Optional[str] = None
    TYPE: str = field(init=False, default="rca_status")


@dataclass(frozen=True)
class RcaReasoningEvent(_WsEvent):
    """Per-turn native thinking + verbalized text."""

    message_id: str
    turn: Optional[int] = None
    reasoning: Optional[str] = None
    content: Optional[str] = None
    TYPE: str = field(init=False, default="rca_reasoning")


@dataclass(frozen=True)
class RcaStepStartEvent(_WsEvent):
    """A tool call is about to run. ``args`` is an open tool-dependent map."""

    message_id: str
    call_id: Optional[str] = None
    tool: Optional[str] = None
    args: Optional[dict] = None
    turn: Optional[int] = None
    TYPE: str = field(init=False, default="rca_step_start")


@dataclass(frozen=True)
class RcaStepResultEvent(_WsEvent):
    """A tool call finished. ``result`` is the raw tool handler return."""

    message_id: str
    call_id: Optional[str] = None
    tool: Optional[str] = None
    result: Any = None
    turn: Optional[int] = None
    TYPE: str = field(init=False, default="rca_step_result")


@dataclass(frozen=True)
class RcaSynthesisEvent(_WsEvent):
    """Terminal synthesis: root cause + fix + grounding."""

    message_id: str
    synthesis: Optional[str] = None
    fix: Optional[str] = None
    confidence: Optional[str] = None
    evidence_trace_ids: list[str] = field(default_factory=list)
    suggested_questions: list[str] = field(default_factory=list)
    TYPE: str = field(init=False, default="rca_synthesis")


@dataclass(frozen=True)
class RcaErrorEvent(_WsEvent):
    """A mid-run or run-failed error surfaced to the FE."""

    message_id: str
    error: str = "Cluster analysis failed"
    TYPE: str = field(init=False, default="error")


WsEvent = (
    RcaStatusEvent
    | RcaReasoningEvent
    | RcaStepStartEvent
    | RcaStepResultEvent
    | RcaSynthesisEvent
    | RcaErrorEvent
)

WS_EVENT_TYPES: tuple[type[_WsEvent], ...] = (
    RcaStatusEvent,
    RcaReasoningEvent,
    RcaStepStartEvent,
    RcaStepResultEvent,
    RcaSynthesisEvent,
    RcaErrorEvent,
)
