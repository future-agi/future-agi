"""Shared scoring helpers for the prompt optimiser's eval paths.

Used by ``SimulationEvaluator`` and ``DirectEvaluator`` so both apply an
eval's ``reverse_output`` the same way: exactly once.
"""

from typing import Any


class ScoringTemplate:
    """Read-only view of an eval template for ``score_eval_output``.

    Serialized templates (the Temporal proxy, templates rebuilt from
    execution data) may not carry ``output_type_normalized``,
    ``choice_scores`` or ``multi_choice``. A Pass/Fail template is then read
    from ``config["output"]`` so its verdict scores 1.0 / 0.0.
    """

    def __init__(self, template: Any):
        self._template = template
        config = getattr(template, "config", None) or {}
        output_type = getattr(template, "output_type_normalized", None)
        if not output_type and config.get("output") == "Pass/Fail":
            output_type = "pass_fail"
        self.output_type_normalized = output_type
        self.choice_scores = getattr(template, "choice_scores", None)
        self.multi_choice = getattr(template, "multi_choice", False)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._template, name)


def evaluator_reverses(eval_instance: Any) -> bool:
    """Whether the evaluator that ran applied ``reverse_output`` itself.

    The agent evaluator and the decision-model evaluators keep the
    effective ``reverse_output`` (template, version and binding layers
    already resolved) as ``_reverse_output`` and flip their own failure bit
    with it; other evaluators do not.
    """
    return getattr(eval_instance, "_reverse_output", False) is True


def reverse_score(
    score: float | None,
    eval_template: Any,
    scoring_template: ScoringTemplate,
    evaluator_reverses: bool,
) -> float | None:
    """Apply ``reverse_output`` to a 0-1 score exactly once.

    Reversal applies when the template sets ``reverse_output`` or the
    evaluator that ran resolved it to True from its version or binding.
    A Pass/Fail verdict is read from the evaluator's failure bit; when the
    evaluator already applied ``reverse_output`` to that bit, the verdict
    is final and is not flipped again. Raw scores and choice scores are
    never flipped by the evaluator, so they are flipped here.
    """
    config = getattr(eval_template, "config", None) or {}
    if score is None:
        return score
    if not (config.get("reverse_output", False) or evaluator_reverses):
        return score
    if evaluator_reverses and scoring_template.output_type_normalized == "pass_fail":
        return score
    return 1.0 - score
