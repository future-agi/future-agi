"""Which values of ``result`` can be stored as a verdict, for every agent evaluation."""

from __future__ import annotations

import math
from typing import Any

from agentic_eval.core.utils.llm_payloads import is_valid_choices_result


class UnusableVerdictError(ValueError):
    """The value of ``result`` is no verdict for this output type."""


def refuse_unusable_verdict(
    value: Any,
    *,
    output_type: str,
    choices: list[str] | None,
    multi_choice: bool = False,
) -> None:
    """Raise ``UnusableVerdictError`` unless ``value`` can be stored as a verdict.

    A score outside 0..1 passes: it is clamped where it is stored.
    """
    if output_type in ("score", "numeric"):
        try:
            finite = math.isfinite(float(value))
        except (ValueError, TypeError):
            finite = False
        if not finite:
            raise UnusableVerdictError(output_type)
    elif output_type == "choices" and choices:
        if not is_valid_choices_result(value, choices, multi_choice=multi_choice):
            raise UnusableVerdictError(output_type)
    elif output_type in ("Pass/Fail", "choices"):
        # "choices" without any choices is prompted as Pass/Fail.
        if str(value).lower() not in ("pass", "fail"):
            raise UnusableVerdictError(output_type)
    elif output_type != "reason":
        # A reason-only eval records the explanation and has no verdict. An
        # unrecognised type must not pass unvalidated.
        raise UnusableVerdictError(output_type)


def score_outside_range(value: Any, output_type: str) -> bool:
    """Whether a usable score lies outside 0..1 and would have to be clamped."""
    return output_type in ("score", "numeric") and not 0.0 <= float(value) <= 1.0
