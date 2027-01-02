"""Shared input-validation rules for eval execution.

See ``docs/superpowers/specs/2026-05-18-eval-optional-inputs-design.md``
for the full rationale and rules matrix.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError


class MissingEvalInputError(EvalConfigError):
    """A declared evaluation input was explicitly supplied empty.

    ``fields`` names the empty inputs, sorted, so a caller can store them.
    """

    def __init__(self, message: str, *, fields: tuple[str, ...] | list[str] = ()):
        super().__init__(message)
        self.fields = tuple(fields)


class NotGivenInput(str):
    """An input that nobody sent or mapped.

    Evaluators read it as the empty text they always got for it. Only LLM and v2 agent
    judges ask (``was_given``): an agent that said nothing is judged, an answer
    that was forgotten is not.
    """

    __slots__ = ()


NOT_GIVEN = NotGivenInput()


def was_given(values: Mapping[str, Any], key: str) -> bool:
    """Whether the caller sent or mapped ``key``, with or without content."""
    return key in values and not isinstance(values[key], NotGivenInput)


def validate_eval_configuration(eval_id: str, evaluator) -> None:
    """Check the resolved deterministic rubric, not an unversioned template.

    Protect intentionally has no rubric. Other evaluators own their own
    validation; in particular, do not classify arbitrary ValueErrors as config.
    """
    if eval_id != "DeterministicEvaluator":
        return

    from agentic_eval.core.utils.model_config import ModelConfigs
    from evaluations.engine.registry import get_eval_class

    # Model binding can replace a deterministic template's engine (e.g. Jev).
    eval_class: type[Any] = get_eval_class(eval_id)
    if not isinstance(evaluator, eval_class):
        return
    if evaluator.provider in {
        ModelConfigs.PROTECT.provider,
        ModelConfigs.PROTECT_FLASH.provider,
    }:
        return
    if not evaluator.rule_prompt or not evaluator.rule_prompt.strip():
        raise EvalConfigError(
            "Evaluation criteria (rule_prompt) are required. Add grading instructions."
        )


PARTIAL_INPUT_WARNING_TYPE = "partial_input"

PARTIAL_INPUT_MESSAGE = (
    "Eval ran with some inputs empty. "
    "Result may be less reliable. "
    "Ignore if this is intentional."
)


def is_empty_value(value: Any) -> bool:
    """Return True when ``value`` is effectively empty for eval purposes."""
    if value is None:
        return True
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return True
        try:
            parsed = json.loads(stripped)
        except (TypeError, ValueError):
            return False
        if parsed == value:
            return False
        return is_empty_value(parsed)
    if isinstance(value, (list, tuple, set)):
        return len(value) == 0 or all(is_empty_value(item) for item in value)
    if isinstance(value, dict):
        return len(value) == 0 or all(is_empty_value(item) for item in value.values())
    return False


def _normalize_key_set(keys: Any) -> set[str]:
    if not keys:
        return set()
    if isinstance(keys, str):
        return {keys}
    try:
        return {str(key) for key in keys if key is not None}
    except TypeError:
        return {str(keys)}


def _declared_keys(config: dict[str, Any]) -> set[str]:
    return _normalize_key_set(config.get("required_keys")) | _normalize_key_set(
        config.get("optional_keys")
    )


def allow_empty_optional_keys(config: dict[str, Any]) -> bool:
    """Return True when empty values are permitted for ``optional_keys``.

    Agent evaluators render empty optional inputs as ``"(not provided)"``
    and grade against the remaining inputs (e.g. outbound calls with no
    prior user input). Non-agent evaluators such as ``CustomCodeEval``
    (e.g. ``non_llm_context_precision``) declare ``optional_keys`` only for
    conditionally used parameters and must still reject explicitly empty
    values.
    """
    return config.get("eval_type_id") == "AgentEvaluator"


def _missing_input_message(missing_keys: list[str]) -> str:
    """Name a single empty input directly; list several as alternatives."""
    keys_label = ", ".join(f"'{key}'" for key in missing_keys)
    if len(missing_keys) == 1:
        return f"No input received for {keys_label}. Please check your input."
    return f"No input received for any of {keys_label}. Please check your inputs."


def validate_eval_inputs(
    eval_template, values: dict[str, Any], mapped_keys: Any | None = None
) -> tuple[dict | None, dict[str, Any]]:
    """Apply the partial-input rules and normalize the input kwargs.

    ``mapped_keys`` is the set of declared eval variables that are actually
    wired for this run. Dataset/tracing callers should pass it so unmapped
    template variables do not create spurious warnings or all-empty errors.
    Direct callers without mapping metadata keep the historical fallback:
    every declared variable is considered expected.
    """
    config = getattr(eval_template, "config", None) or {}
    declared_keys = _declared_keys(config)
    if not declared_keys:
        return None, values

    if mapped_keys is None:
        keys_to_check = declared_keys
    else:
        keys_to_check = declared_keys & _normalize_key_set(mapped_keys)

    is_custom_eval = bool(config.get("custom_eval", False))

    if not keys_to_check:
        # A custom eval invoked with mapped_keys explicitly empty (or
        # disjoint from declared_keys) means the operator wired nothing
        # to the eval — bypassing here would let an unmapped run reach
        # the engine. Trip the all-empty guard so the failure mode
        # matches "every mapped input empty".
        if is_custom_eval and mapped_keys is not None:
            missing = sorted(declared_keys)
            raise MissingEvalInputError(_missing_input_message(missing), fields=missing)
        return None, values

    if is_custom_eval:
        empty = sorted(
            k for k in keys_to_check if k not in values or is_empty_value(values.get(k))
        )
        nonempty = sorted(
            k
            for k in keys_to_check
            if k in values and not is_empty_value(values.get(k))
        )

        if not nonempty:
            raise MissingEvalInputError(_missing_input_message(empty), fields=empty)

        normalized = dict(values)
        for k in declared_keys:
            if k not in normalized:
                normalized[k] = NOT_GIVEN

        warning = None
        if empty:
            warning = {
                "type": PARTIAL_INPUT_WARNING_TYPE,
                "empty_keys": empty,
                "filled_keys": nonempty,
                "message": PARTIAL_INPUT_MESSAGE,
            }
        return warning, normalized

    optional_keys = (
        _normalize_key_set(config.get("optional_keys"))
        if allow_empty_optional_keys(config)
        else set()
    )
    for key in sorted(k for k in keys_to_check if k in values):
        if key in optional_keys:
            continue
        if is_empty_value(values[key]):
            raise MissingEvalInputError(_missing_input_message([key]), fields=(key,))
    return None, values
