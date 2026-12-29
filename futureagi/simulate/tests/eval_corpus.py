"""The stored evaluation entry corpus shared by the read-model parity tests.

The ORM path scores in SQL and the scan ports those rules to Python. This
corpus is the guard that keeps the two in sync: it crosses every stored entry
shape with every scoring spec, so a rule changed on one side only fails there.
The analytics parity tests grade the same corpus through every analytics
surface and compare each with run results.
"""

import itertools
from typing import Any

_ABSENT: Any = object()
CORPUS_STATUSES = [
    _ABSENT,
    None,
    "",
    "completed",
    "Completed",
    " pending ",
    "\tpending",
    "skipped",
    "error",
    "\terror",
    "Failed",
    "failed",
    "timed_out",
]
CORPUS_OUTPUTS = [
    _ABSENT,
    None,
    *("pass", " PASS", "Passed", "fail", "FAILED ", "failed", "true", "False"),
    *("yes", "No", "success", "unsuccessful", "safe", " Unsafe ", "maybe", ""),
    # Spaces outside ASCII, spelt by code point so they stay visible.
    *("SAFE" + chr(0x3000), chr(0x2028) + "unsafe" + chr(0x2000), "safe" + chr(0xA0)),
    "abc",
    True,
    False,
    *(0, 1, 0.5, 0.3, 0.69, 80, 50, -2),
    *("0.5", " 65", "+1e-1", "-3"),
    {"score": 0.9},
    {"score": "0.3"},
    {"result": "pass"},
    {"output": "fail"},
    {"choice": "safe"},
    {"value": 70},
    {"score": None, "value": 3},
    {"label": "x"},
    ["safe", "maybe"],
    [["unsafe"]],
    [[[["maybe"]]]],
    ["PASS"],
    [],
    {"choices": ["safe ", "\tunsafe"]},
    {"choices": [["maybe"], "unsafe"]},
    {"choice": "maybe", "choices": []},
    {"failure": True},
    {"failure": False},
]
CORPUS_OUTPUT_TYPES = [
    _ABSENT,
    "pass/fail",
    "pass_fail",
    "Pass_Fail",
    "percentage",
    "x",
]
CORPUS_SOURCES = [_ABSENT, "harness", "other"]
# (name, template fields) per scoring spec; thresholds sit on corpus outputs.
CORPUS_SPECS = [
    ("pass fail", {"output_type_normalized": "pass_fail", "pass_threshold": 0.5}),
    (
        "pass fail without threshold",
        {"output_type_normalized": "pass_fail", "binding": {"pass_threshold": True}},
    ),
    ("percentage", {"output_type_normalized": "percentage", "pass_threshold": 0.5}),
    (
        "percentage without threshold",
        {"output_type_normalized": "percentage", "binding": {"pass_threshold": "x"}},
    ),
    (
        "reversed percentage",
        {
            "output_type_normalized": "percentage",
            "pass_threshold": 0.3,
            "binding": {"reverse_output": True},
        },
    ),
    (
        "choices",
        {
            "output_type_normalized": "deterministic",
            "pass_threshold": 0.5,
            "choice_scores": {"safe": 1.0, "unsafe": 0.0, "maybe": 0.5},
        },
    ),
    (
        "reversed choices",
        {
            "output_type_normalized": "deterministic",
            "pass_threshold": 0.5,
            "choice_scores": {"safe": 2, "unsafe": -1},
            "binding": {"reverse_output": True},
        },
    ),
]


def _corpus_entries(output_type: Any) -> list[dict[str, Any]]:
    entries = []
    for status, output, source in itertools.product(
        CORPUS_STATUSES, CORPUS_OUTPUTS, CORPUS_SOURCES
    ):
        fields = {
            "status": status,
            "output": output,
            "output_type": output_type,
            "source": source,
        }
        entries.append({k: v for k, v in fields.items() if v is not _ABSENT})
    # An eval whose input was empty: kept apart from errors, but the call is not scored on it.
    for status, reason_code, output in itertools.product(
        ["skipped", "completed", " Pending", _ABSENT],
        ["input_missing", "Input_Missing", "other", None, 7, _ABSENT],
        ["Passed", _ABSENT],
    ):
        fields = {
            "status": status,
            "reason_code": reason_code,
            "output": output,
            "output_type": output_type,
        }
        entries.append({k: v for k, v in fields.items() if v is not _ABSENT})
    return entries


def corpus_id(value: Any) -> str:
    """The parametrize id of a corpus output type."""
    return "absent" if value is _ABSENT else repr(value)
