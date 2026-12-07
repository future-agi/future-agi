"""The evaluation template the agent optimiser grades with.

Interface only: each function raises until it is written.
"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class OptimiserEvalTemplate:
    # Everything after the call reads this template.
    template: Any
    # The version resolved, or None.
    version: Any | None
    # True only when the setting is on and the saved row was read.
    built_from_row: bool


def template_for_optimiser_eval(held_template) -> OptimiserEvalTemplate:
    raise NotImplementedError


def model_for_optimiser_eval(
    *, binding_model, template, fallback_model=None
) -> str | None:
    raise NotImplementedError


def stored_binding_model(eval_data: dict) -> str | None:
    raise NotImplementedError
