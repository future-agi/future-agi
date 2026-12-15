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
    measured: bool = Field(
        default=True,
        description=(
            "False when nothing was graded for this input: every eval was "
            "refused before anything was sent, or the model call that makes "
            "the output to grade failed. The score is then only a "
            "placeholder, never averaged or ranked."
        ),
    )


def measured_results(results: list[EvaluationResult]) -> list[EvaluationResult]:
    """The results that were graded, in their order."""
    return [result for result in results if result.measured]


def average_score(results: list[EvaluationResult]) -> float:
    """The mean score of the measured results; 0.0 when none was measured.

    0.0 is what every optimiser already gives a pass with no results.
    """
    measured = measured_results(results)
    if not measured:
        return 0.0
    return sum(result.score for result in measured) / len(measured)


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
