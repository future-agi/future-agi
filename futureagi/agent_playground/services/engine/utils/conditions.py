"""Pure validation and evaluation logic for the conditional (If/Else) node."""

from __future__ import annotations

import json
import math
import re
from typing import Any, Final

import regex

from agent_playground.services.engine.utils.json_path import (
    parse_json_container,
    parse_variable,
    resolve_variable_or_none,
)

ELSE_BRANCH_ID: Final = "else"
OPERATORS: Final = frozenset(
    {
        "==",
        "!=",
        ">",
        "<",
        ">=",
        "<=",
        "contains",
        "not_contains",
        "is_empty",
        "is_not_empty",
        "matches",
    }
)
UNARY_OPERATORS: Final = frozenset({"is_empty", "is_not_empty"})
LOGICAL_OPERATORS: Final = frozenset({"and", "or"})

MAX_BRANCHES: Final = 10
MAX_CONDITIONS_PER_BRANCH: Final = 20
MAX_REFERENCE_CHARS: Final = 100
MAX_LABEL_CHARS: Final = 100
MAX_LITERAL_CHARS: Final = 10_000
MAX_PATTERN_CHARS: Final = 500
MAX_JSON_PARSE_CHARS: Final = 100_000
MAX_NUMBER_CHARS: Final = 100
REGEX_TIMEOUT_SECONDS: float = 0.5

BRANCH_ID_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,39}")
CONFIG_KEY_RE: Final = re.compile(r"[a-z][a-z0-9_]*")
_NUMBER_RE: Final = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")
_INT_RE: Final = re.compile(r"[+-]?\d+")


def default_config() -> dict[str, Any]:
    """Return the initial config seeded on a new conditional node."""
    return {
        "branches": [
            {
                "id": "if",
                "label": "If",
                "logical_operator": "and",
                "conditions": [],
            }
        ]
    }


def single_reference(value: Any) -> str | None:
    """Return the inner variable ref when value is a single {{ref}}, else None."""
    if not isinstance(value, str):
        return None
    # Plain string checks instead of a regex: a lazy group between optional
    # whitespace runs backtracked in cubic time on long whitespace input, and
    # this runs on user-supplied node config before any length cap.
    stripped = value.strip()
    if not (stripped.startswith("{{") and stripped.endswith("}}")):
        return None
    inner = stripped[2:-2]
    if "{" in inner or "}" in inner:
        return None
    ref = inner.strip()
    return ref or None


def config_errors(config: Any, *, strict: bool) -> list[str]:
    """Validate conditional node config and return path-prefixed error messages."""
    if not isinstance(config, dict):
        return ["config: must be an object"]

    errors: list[str] = []
    for key in config:
        if not isinstance(key, str) or CONFIG_KEY_RE.fullmatch(key) is None:
            errors.append(f"{key}: invalid config key")

    branches = config.get("branches", [])
    if not isinstance(branches, list):
        errors.append("branches: must be a list")
        return errors

    if len(branches) > MAX_BRANCHES:
        errors.append(f"branches: at most {MAX_BRANCHES} branches allowed")
    if strict and len(branches) == 0:
        errors.append("branches: at least one branch is required")

    seen_branch_ids: set[str] = set()
    refs: list[str] = []

    for i, branch in enumerate(branches):
        b_path = f"branches[{i}]"
        if not isinstance(branch, dict):
            errors.append(f"{b_path}: must be an object")
            continue

        branch_id = branch.get("id")
        if not isinstance(branch_id, str) or BRANCH_ID_RE.fullmatch(branch_id) is None:
            errors.append(f"{b_path}.id: must match {BRANCH_ID_RE.pattern}")
        elif branch_id == ELSE_BRANCH_ID:
            errors.append(f"{b_path}.id: '{ELSE_BRANCH_ID}' is reserved")
        elif branch_id in seen_branch_ids:
            errors.append(f"{b_path}.id: duplicate branch id '{branch_id}'")
        else:
            seen_branch_ids.add(branch_id)

        if "label" in branch:
            label = branch["label"]
            if not isinstance(label, str):
                errors.append(f"{b_path}.label: must be a string")
            elif len(label) > MAX_LABEL_CHARS:
                errors.append(
                    f"{b_path}.label: exceeds maximum length of {MAX_LABEL_CHARS}"
                )

        if "logical_operator" in branch:
            logical_op = branch["logical_operator"]
            if not isinstance(logical_op, str) or logical_op not in LOGICAL_OPERATORS:
                errors.append(
                    f"{b_path}.logical_operator: must be one of {sorted(LOGICAL_OPERATORS)}"
                )

        conditions = branch.get("conditions", [])
        if not isinstance(conditions, list):
            errors.append(f"{b_path}.conditions: must be a list")
            continue

        if len(conditions) > MAX_CONDITIONS_PER_BRANCH:
            errors.append(
                f"{b_path}.conditions: at most {MAX_CONDITIONS_PER_BRANCH} conditions allowed"
            )
        if strict and len(conditions) == 0:
            errors.append(f"{b_path}.conditions: at least one condition is required")

        for j, cond in enumerate(conditions):
            c_path = f"{b_path}.conditions[{j}]"
            if not isinstance(cond, dict):
                errors.append(f"{c_path}: must be an object")
                continue

            left = cond.get("left", "")
            if not isinstance(left, str):
                errors.append(f"{c_path}.left: must be a string")
            elif left:
                left_ref = single_reference(left)
                if left_ref is None:
                    errors.append(
                        f"{c_path}.left: must be a single variable reference like '{{{{Node.port}}}}'"
                    )
                elif len(left_ref) > MAX_REFERENCE_CHARS:
                    errors.append(
                        f"{c_path}.left: reference exceeds maximum length of {MAX_REFERENCE_CHARS}"
                    )
                else:
                    refs.append(left_ref)
            elif strict:
                errors.append(f"{c_path}.left: is required")

            op = cond.get("operator", "")
            op_valid = False
            if not isinstance(op, str):
                errors.append(f"{c_path}.operator: must be a string")
            elif op:
                if op not in OPERATORS:
                    errors.append(f"{c_path}.operator: unsupported operator '{op}'")
                else:
                    op_valid = True
            elif strict:
                errors.append(f"{c_path}.operator: is required")

            if op == "matches":
                if "right" not in cond:
                    if strict:
                        errors.append(
                            f"{c_path}.right: matches requires a non-empty string pattern"
                        )
                else:
                    right = cond["right"]
                    if single_reference(right) is not None:
                        errors.append(
                            f"{c_path}.right: matches pattern cannot be a variable reference"
                        )
                    elif isinstance(right, str) and right:
                        if len(right) > MAX_PATTERN_CHARS:
                            errors.append(
                                f"{c_path}.right: pattern exceeds maximum length of {MAX_PATTERN_CHARS}"
                            )
                        else:
                            try:
                                regex.compile(right)
                            except regex.error as exc:
                                errors.append(
                                    f"{c_path}.right: invalid regular expression ({exc})"
                                )
                    elif strict:
                        errors.append(
                            f"{c_path}.right: matches requires a non-empty string pattern"
                        )
            elif op_valid and op not in UNARY_OPERATORS:
                if "right" not in cond:
                    if strict:
                        errors.append(
                            f"{c_path}.right: is required for operator '{op}'"
                        )
                else:
                    right = cond["right"]
                    right_ref = single_reference(right)
                    if right_ref is not None:
                        if len(right_ref) > MAX_REFERENCE_CHARS:
                            errors.append(
                                f"{c_path}.right: reference exceeds maximum length of {MAX_REFERENCE_CHARS}"
                            )
                        else:
                            refs.append(right_ref)
                    try:
                        serialized = json.dumps(right)
                    except (TypeError, ValueError):
                        errors.append(f"{c_path}.right: must be JSON-serializable")
                    else:
                        if len(serialized) > MAX_LITERAL_CHARS:
                            errors.append(
                                f"{c_path}.right: value exceeds maximum serialized length of {MAX_LITERAL_CHARS}"
                            )
            elif isinstance(op, str) and op == "" and "right" in cond:
                right_ref = single_reference(cond["right"])
                if right_ref is not None:
                    if len(right_ref) > MAX_REFERENCE_CHARS:
                        errors.append(
                            f"{c_path}.right: reference exceeds maximum length of {MAX_REFERENCE_CHARS}"
                        )
                    else:
                        refs.append(right_ref)

    plain_refs: list[str] = []
    dotted_parents: set[str] = set()
    for ref in refs:
        parsed = parse_variable(ref)
        if parsed.is_dot_notation:
            if parsed.parent_node_name is not None:
                dotted_parents.add(parsed.parent_node_name)
        else:
            plain_refs.append(ref)

    reserved_names = seen_branch_ids | {ELSE_BRANCH_ID}
    reported_plain_branch: set[str] = set()
    reported_plain_parent: set[str] = set()
    for ref in plain_refs:
        if ref in reserved_names and ref not in reported_plain_branch:
            errors.append(f"config: variable '{ref}' collides with branch id '{ref}'")
            reported_plain_branch.add(ref)
        if ref in dotted_parents and ref not in reported_plain_parent:
            errors.append(
                f"config: variable '{ref}' collides with referenced node '{ref}'"
            )
            reported_plain_parent.add(ref)

    return errors


def config_references(config: Any) -> list[str]:
    """Return ordered, unique variable references used across all branches."""
    if not isinstance(config, dict):
        return []
    branches = config.get("branches")
    if not isinstance(branches, list):
        return []

    seen: set[str] = set()
    refs: list[str] = []
    for branch in branches:
        if not isinstance(branch, dict):
            continue
        conditions = branch.get("conditions")
        if not isinstance(conditions, list):
            continue
        for cond in conditions:
            if not isinstance(cond, dict):
                continue
            left_ref = single_reference(cond.get("left"))
            if left_ref is not None and left_ref not in seen:
                seen.add(left_ref)
                refs.append(left_ref)
            op = cond.get("operator", "")
            if op is None:
                op = ""
            if isinstance(op, str) and op not in UNARY_OPERATORS and op != "matches":
                right_ref = single_reference(cond.get("right"))
                if right_ref is not None and right_ref not in seen:
                    seen.add(right_ref)
                    refs.append(right_ref)
    return refs


def branch_ports(config: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return desired (port_display_name, metadata) pairs for all branches plus else."""
    branches = config.get("branches", []) if isinstance(config, dict) else []
    if not isinstance(branches, list):
        branches = []

    ports: list[tuple[str, dict[str, Any]]] = []
    for i, branch in enumerate(branches):
        if not isinstance(branch, dict):
            continue
        branch_id = branch.get("id")
        if not isinstance(branch_id, str):
            continue
        label = branch.get("label")
        default_label = "If" if i == 0 else f"Else if {i}"
        branch_label = label if isinstance(label, str) and label else default_label
        ports.append(
            (
                branch_id,
                {"branch_label": branch_label, "branch_index": i},
            )
        )

    ports.append(
        (
            ELSE_BRANCH_ID,
            {"branch_label": "Else", "branch_index": len(branches)},
        )
    )
    return ports


def _to_number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        stripped = value.strip()
        if len(stripped) > MAX_NUMBER_CHARS or _NUMBER_RE.fullmatch(stripped) is None:
            return None
        try:
            if _INT_RE.fullmatch(stripped) is not None:
                num: int | float = int(stripped)
            else:
                num = float(stripped)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _to_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return None


def _number_to_str(value: int | float) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _equals(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        ba, bb = _to_bool(a), _to_bool(b)
        return ba is not None and bb is not None and ba == bb
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        na, nb = _to_number(a), _to_number(b)
        return na is not None and nb is not None and na == nb
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        ja = parse_json_container(a, MAX_JSON_PARSE_CHARS)
        jb = parse_json_container(b, MAX_JSON_PARSE_CHARS)
        return ja is not None and jb is not None and ja == jb
    return False


def _contains(container: Any, item: Any) -> bool:
    if isinstance(container, str):
        if isinstance(item, str):
            return item in container
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            return _number_to_str(item) in container
        return False
    if isinstance(container, list):
        return any(_equals(element, item) for element in container)
    if isinstance(container, dict):
        return isinstance(item, str) and item in container
    return False


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return False


def evaluate(left: Any, operator: str, right: Any) -> bool:
    """Evaluate a single condition against resolved operands."""
    if operator == "==":
        return _equals(left, right)
    if operator == "!=":
        return not _equals(left, right)
    if operator in (">", "<", ">=", "<="):
        na, nb = _to_number(left), _to_number(right)
        if na is not None and nb is not None:
            if operator == ">":
                return na > nb
            if operator == "<":
                return na < nb
            if operator == ">=":
                return na >= nb
            return na <= nb
        if isinstance(left, str) and isinstance(right, str):
            if operator == ">":
                return left > right
            if operator == "<":
                return left < right
            if operator == ">=":
                return left >= right
            return left <= right
        return False
    if operator == "contains":
        return _contains(left, right)
    if operator == "not_contains":
        return not _contains(left, right)
    if operator == "is_empty":
        return _is_empty(left)
    if operator == "is_not_empty":
        return not _is_empty(left)
    if operator == "matches":
        if isinstance(left, str):
            text = left
        elif isinstance(left, (int, float)) and not isinstance(left, bool):
            text = _number_to_str(left)
        else:
            return False
        if not isinstance(right, str):
            return False
        try:
            return (
                regex.search(
                    right,
                    text,
                    timeout=REGEX_TIMEOUT_SECONDS,
                    concurrent=True,
                )
                is not None
            )
        except TimeoutError as exc:
            raise ValueError(f"Regex {right[:50]!r} timed out") from exc
    raise ValueError(f"Unsupported operator: {operator!r}")


def _eval_condition(cond: dict[str, Any], inputs: dict[str, Any]) -> bool:
    op: str = cond["operator"]
    left_ref = single_reference(cond.get("left"))
    left_val = (
        resolve_variable_or_none(left_ref, inputs, MAX_JSON_PARSE_CHARS)
        if left_ref is not None
        else None
    )
    if op in UNARY_OPERATORS:
        right_val: Any = None
    else:
        raw_right = cond.get("right")
        right_ref = single_reference(raw_right) if op != "matches" else None
        right_val = (
            resolve_variable_or_none(right_ref, inputs, MAX_JSON_PARSE_CHARS)
            if right_ref is not None
            else raw_right
        )
    return evaluate(left_val, op, right_val)


def select_branch(config: dict[str, Any], inputs: dict[str, Any]) -> str:
    """Evaluate branches in order and return the first matching branch id or else."""
    for branch in config.get("branches", []):
        conditions = branch.get("conditions", [])
        if not conditions:
            continue
        logical_op = branch.get("logical_operator", "and")
        results = (_eval_condition(cond, inputs) for cond in conditions)
        matched = any(results) if logical_op == "or" else all(results)
        if matched:
            return str(branch["id"])
    return ELSE_BRANCH_ID
