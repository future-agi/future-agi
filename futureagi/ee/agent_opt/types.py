from pydantic import BaseModel, Field
from typing import Any, List, Dict, Optional


class LLMMessage(BaseModel):
    """Every message sent and received by the LLM MUST follow this format."""

    role: str
    content: str
    name: Optional[str] = None
    function_call: Optional[str] = None
    tool_call_id: Optional[str] = None


class EvaluationResult(BaseModel):
    """
    A standardized  result from a single evaluation.
    """

    score: float = Field(..., description="The normalized score (0.0 to 1.0).")
    reason: str = Field("", description="The explanation for the score.")
    metadata: Dict[str, Any] = Field(
        default_factory=dict, description="Any other metadata from the evaluator."
    )


# Metadata flag for a result where no scoring component produced a score.
# Its ``score`` is a placeholder and must stay out of every average.
SCORING_FAILED = "scoring_failed"


def is_unscored(result: EvaluationResult) -> bool:
    metadata = getattr(result, "metadata", None)
    return isinstance(metadata, dict) and metadata.get(SCORING_FAILED) is True


def scored_average(results: list[EvaluationResult]) -> float | None:
    """Mean score of the scored results; ``None`` when none was scored."""
    scores = [r.score for r in results if not is_unscored(r)]
    return sum(scores) / len(scores) if scores else None


class IterationHistory(BaseModel):
    """
    A detailed record of a single optimization iteration.
    """

    prompt: str
    average_score: float
    individual_results: Dict[str, EvaluationResult]


class OptimizationResult(BaseModel):
    """Output Model to hold the results of an optimization run."""

    best_prompt: str
    history: List[IterationHistory]
    final_score: float = 0.0
    best_index: int = 0
    stepper_state: Optional[Dict[str, Any]] = None
