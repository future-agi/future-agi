"""Few-shot examples that carry the right verdict, as text for a judge's prompt.

A plain ``{input, output}`` example is a sample conversation turn. One with a
verdict, an expected answer or a rationale shows how to judge: sent as a turn, a
failing answer would read as a reply the judge gave itself.
"""

from collections.abc import Iterable
from typing import Any

_JUDGEMENT_FIELDS = ("expected_output", "verdict", "rationale")
_VERDICTS = {
    "pass": "Pass",
    "passed": "Pass",
    "positive": "Pass",
    "fail": "Fail",
    "failed": "Fail",
    "negative": "Fail",
}

JUDGED_EXAMPLES_HEADER = (
    "## Few-Shot Examples\n\n"
    "Each example shows an input, the output that was judged and the correct "
    "judgement of it. Judge the real input by the same standard:"
)


def _filled(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def is_literal_example(example: Any) -> bool:
    """An example that holds its own text, not a reference to a dataset."""
    return isinstance(example, dict) and (
        "input" in example
        or "output" in example
        or any(_filled(example.get(field)) for field in _JUDGEMENT_FIELDS)
    )


def is_judged_example(example: Any) -> bool:
    return is_literal_example(example) and any(
        _filled(example.get(field)) for field in (*_JUDGEMENT_FIELDS, "label")
    )


def judged_example_text(example: dict, number: int) -> str:
    """Every filled part of one judged example, named for what it is."""
    verdict = example.get("verdict")
    if not _filled(verdict):
        verdict = example.get("label")
    if _filled(verdict):
        verdict = _VERDICTS.get(str(verdict).strip().lower(), verdict)
    parts = [f"### Example {number}"]
    for title, value in (
        ("Input:\n", example.get("input")),
        ("Output that was judged:\n", example.get("output")),
        ("Expected answer:\n", example.get("expected_output")),
        ("Correct verdict: ", verdict),
        ("Correct score: ", example.get("score")),
        ("Why: ", example.get("rationale")),
    ):
        if _filled(value):
            parts.append(f"{title}{value}")
    return "\n".join(parts)


def judged_examples_section(examples: Iterable[Any] | None) -> str:
    """The prompt section for the judged examples among ``examples``, or ``""``."""
    judged = [example for example in examples or [] if is_judged_example(example)]
    if not judged:
        return ""
    texts = [judged_example_text(example, n) for n, example in enumerate(judged, 1)]
    return "\n\n".join([JUDGED_EXAMPLES_HEADER, *texts])
