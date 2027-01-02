"""Shared LLM-as-a-judge output contract, instructions, and failure helpers."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from agentic_eval.core.llm.judge_text_sanitizer import WITHHELD_REFERENCE_PLACEHOLDER

SUPPORTED_OUTPUT_TYPES: tuple[str, ...] = ("Pass/Fail", "score", "numeric", "choices")

PASS_FAIL_JUDGE_INSTRUCTIONS = (
    "You MUST return a JSON object with the following fields:\n"
    "- result: Result must be either 'Pass' or 'Fail'.\n"
    "- explanation: An explanation of why the result is Pass or Fail.\n"
)

SCORE_JUDGE_INSTRUCTIONS = (
    "You MUST return a JSON object with the following fields:\n"
    "- result: A NUMERIC score between 0.0 and 1.0 in increments of 0.1. "
    "Do NOT return text labels.\n"
    "- explanation: An explanation of the score.\n"
)

# A link to a picture or a film is only an address. Without a word about it, judges
# told what the film shows, and passed a caption for the "ff0000" in the address. The
# link itself may be what is judged: "gives the link to the size guide".
LINKED_FILES_NOTE = (
    "Note: for a link in {names} you are given only the address{or_hidden}, not what "
    "is behind it{beside}. {as_text} can be judged as text. Do not claim to know "
    "what stands behind it, unless a tool or another input tells you. If the criteria "
    "depend on that, say that it could not be checked."
)


def linked_files_note(
    names: Iterable[str], *, beside_attached: bool = False, hidden: bool = False
) -> str:
    """What a judge is told of the links in the inputs ``names`` that nobody opened
    for it. ``beside_attached``: one of these inputs also holds a file it does get.
    ``hidden``: the address of one of the links leads to the storage of the platform,
    which takes it out of the text."""
    return LINKED_FILES_NOTE.format(
        names=", ".join(f'"{name}"' for name in names),
        beside=" (other files of these inputs are attached)" if beside_attached else "",
        or_hidden=(
            f", or {WITHHELD_REFERENCE_PLACEHOLDER} where the platform hides the address"
            if hidden
            else ""
        ),
        as_text="An address that you can read" if hidden else "The link itself",
    )


def response_format_schema(
    output_type: str,
    choices: list[str] | None = None,
    multi_choice: bool = False,
) -> dict[str, Any]:
    """Build the json_schema response_format dict for the eval LLM judge."""
    from agentic_eval.core.utils.llm_payloads import (
        strict_json_schema_response_format,
    )

    if output_type in ("score", "numeric"):
        result_schema: dict[str, Any] = {"type": "number"}
    elif output_type == "Pass/Fail":
        result_schema = {"type": "string", "enum": ["Pass", "Fail"]}
    elif output_type == "choices" and choices:
        if multi_choice:
            # NOTE: minItems / uniqueItems are NOT supported by OpenAI's
            # structured-outputs strict mode (returns 400). Keep the
            # array shape with an enum-constrained item type only;
            # "at least one, no duplicates" is enforced downstream.
            result_schema = {
                "type": "array",
                "items": {"type": "string", "enum": list(choices)},
            }
        else:
            result_schema = {"type": "string", "enum": list(choices)}
    else:
        result_schema = {"type": "string"}

    return strict_json_schema_response_format(
        "eval_result",
        {
            "type": "object",
            "properties": {
                "result": result_schema,
                "explanation": {"type": "string"},
            },
            "required": ["result", "explanation"],
        },
    )


def choices_judge_instructions(
    choices: list[str],
    multi_choice: bool = False,
    score_hint: str = "",
) -> str:
    """Choices-typed judge instructions shared across evaluators.

    Returns the system-prompt block describing the choices contract:
    selection wording, JSON object structure, and an optional score hint.
    Identical across AgentEvaluator and CustomPromptEvaluator so both speak
    the same language to the model.
    """
    choices_str = ", ".join(f"'{c}'" for c in choices)
    if multi_choice:
        return (
            f"You MUST select ONE OR MORE of these choices: {choices_str}\n"
            "Do NOT make up new choices. Do NOT return a number. "
            "Return ONLY values from the listed choices.\n"
            "Select every choice that applies — multiple choices are "
            "allowed when more than one is supported by the input.\n"
            f"{score_hint}"
            "You MUST return a JSON object with the following fields:\n"
            f"- result: An ARRAY of strings. Each element MUST be one of: "
            f"{choices_str}. No other values allowed. Do not repeat the same choice.\n"
            "- explanation: An explanation of why you selected those choices.\n"
        )
    return (
        f"You MUST select EXACTLY ONE of these choices: {choices_str}\n"
        "Do NOT make up new choices. Do NOT return a number. "
        "Return ONLY one of the listed choices.\n"
        f"{score_hint}"
        "You MUST return a JSON object with the following fields:\n"
        f"- result: MUST be exactly one of: {choices_str}. No other value is allowed.\n"
        "- explanation: An explanation of why you selected this choice.\n"
    )


def is_valid_choices_result(
    result_value: Any,
    choices: list[str],
    multi_choice: bool = False,
) -> bool:
    """True if ``result_value`` is a recognised verdict for the eval's choices."""
    valid = {str(c).strip().lower() for c in (choices or [])}
    if multi_choice and isinstance(result_value, list):
        actual_list = [str(c).strip().lower() for c in result_value]
        return bool(actual_list) and all(a in valid for a in actual_list)
    return str(result_value).strip().lower() in valid


def compute_choices_failure(
    result_value: Any,
    choices: list[str],
    choice_scores: dict | None,
    pass_threshold: float,
    multi_choice: bool = False,
) -> bool:
    """Pass/fail decision for a ``choices``-typed eval verdict.

    With ``choice_scores``: looks up each picked label and compares against
    ``pass_threshold`` (mean over picks for multi_choice). Without: ordinal
    convention — the first declared choice is the pass label.
    """

    def _norm(s: Any) -> str:
        return str(s).strip().lower()

    if multi_choice and isinstance(result_value, list):
        seen: set[str] = set()
        actual_list: list[str] = []
        for c in result_value:
            norm = _norm(c)
            if norm in seen:
                continue
            seen.add(norm)
            actual_list.append(norm)
        if choice_scores:
            scores_lower = {_norm(k): v for k, v in choice_scores.items()}
            picked: list[float] = []
            for a in actual_list:
                v = scores_lower.get(a)
                if v is not None:
                    try:
                        picked.append(float(v))
                    except (ValueError, TypeError):
                        pass
            if not picked:
                return True
            return (sum(picked) / len(picked)) < pass_threshold
        return any(a != _norm(choices[0]) for a in actual_list)

    actual = _norm(result_value)
    if choice_scores:
        for key, val in choice_scores.items():
            if _norm(key) == actual:
                try:
                    return float(val) < pass_threshold
                except (ValueError, TypeError):
                    return True
        return True
    return actual != _norm(choices[0])


def compute_eval_failure(
    output_type: str,
    result_value: Any,
    *,
    choices: list[str] | None = None,
    choice_scores: dict | None = None,
    pass_threshold: float = 0.5,
    multi_choice: bool = False,
) -> bool:
    """Determine whether an evaluator verdict counts as a failure."""
    if output_type == "Pass/Fail":
        return bool(result_value == "Fail")
    if output_type in ("score", "numeric"):
        if isinstance(result_value, bool):
            return True
        try:
            return float(result_value) < pass_threshold
        except (ValueError, TypeError):
            return True
    if output_type == "choices" and choices:
        return compute_choices_failure(
            result_value,
            choices,
            choice_scores,
            pass_threshold,
            multi_choice=multi_choice,
        )
    return bool(result_value == "Fail")
