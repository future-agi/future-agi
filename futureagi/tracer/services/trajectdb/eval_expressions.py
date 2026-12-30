"""SQL over a stored eval output. Imports nothing of the application."""

from __future__ import annotations

# Structured evals nest their number: {"score": 0.5, "choice": "Partial"}.
EVAL_STRUCTURED_SCORE_KEY = "score"

EVAL_TRUTHY_OUTPUTS = ("passed", "pass", "true", "1")
EVAL_FALSY_OUTPUTS = ("failed", "fail", "false", "0")

# What ``JSONType`` calls a number. A null or a text score is not one.
EVAL_NUMERIC_JSON_TYPES = ("Double", "Int64", "UInt64")

# A bare number written as text, such as "0.8".
EVAL_NUMERIC_OUTPUT_PATTERN = "^-?[0-9]+\\.?[0-9]*$"


def sql_str_set(values: tuple[str, ...]) -> str:
    """An ``IN`` list: ``('pass', '1')``."""
    return "(" + ", ".join(f"'{value}'" for value in values) + ")"


def _json_type(json_args: str) -> str:
    return f"ifNull(JSONType({json_args}), '')"


def _json_string(json_args: str) -> str:
    """``JSONExtractString`` without a key is NULL in TrajectDB, also for text."""
    return f"ifNull(JSONExtract({json_args}, 'String'), '')"


def eval_has_structured_score(json_args: str) -> str:
    """Whether the output nests a number. ``json_args`` is a column, or the
    arguments of a JSON function up to the last key."""
    nested = _json_type(f"{json_args}, '{EVAL_STRUCTURED_SCORE_KEY}'")
    return f"({nested} IN {sql_str_set(EVAL_NUMERIC_JSON_TYPES)})"


def eval_output_presence_expr(json_args: str, output_type: str) -> str:
    """Whether the row holds an output of this type, before a missing one is read
    as a zero."""
    numeric = (
        f"({_json_type(json_args)} IN {sql_str_set(EVAL_NUMERIC_JSON_TYPES)} "
        f"OR {eval_has_structured_score(json_args)})"
    )
    if output_type == "SCORE":
        return numeric
    if output_type == "PASS_FAIL":
        return (
            f"({numeric} OR {_json_type(json_args)} = 'Bool' OR "
            f"lower({_json_string(json_args)}) IN "
            f"{sql_str_set(EVAL_TRUTHY_OUTPUTS + EVAL_FALSY_OUTPUTS)})"
        )
    if output_type in ("CHOICE", "CHOICES"):
        # {choice: ...} and {choices: [...]}, or an older bare label or list. A
        # list counts by its text items: a number in it is not a label.
        labels = [
            f"({_json_type(args)} = 'String' AND {_json_string(args)} != '')"
            for args in (json_args, f"{json_args}, 'choice'")
        ]
        lists = [
            f"({_json_type(args)} = 'Array' AND arrayExists(choice_value -> "
            f"{_json_type('choice_value')} = 'String' AND "
            f"{_json_string('choice_value')} != '', "
            f"ifNull(JSONExtractArrayRaw({args}), [])))"
            for args in (json_args, f"{json_args}, 'choices'")
        ]
        return "(" + " OR ".join(labels + lists) + ")"
    raise ValueError(f"unsupported eval output type: {output_type}")


__all__ = [
    "EVAL_FALSY_OUTPUTS",
    "EVAL_NUMERIC_JSON_TYPES",
    "EVAL_NUMERIC_OUTPUT_PATTERN",
    "EVAL_STRUCTURED_SCORE_KEY",
    "EVAL_TRUTHY_OUTPUTS",
    "eval_has_structured_score",
    "eval_output_presence_expr",
    "sql_str_set",
]
