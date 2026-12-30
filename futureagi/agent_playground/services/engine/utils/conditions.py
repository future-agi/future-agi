"""Pure validation and evaluation logic for the conditional (If/Else) node."""

from __future__ import annotations

import json
import math
import re
from typing import Any, Final

import regex
from jinja2 import TemplateError, nodes
from jinja2.compiler import CodeGenerator, Frame
from jinja2.meta import TrackingCodeGenerator
from jinja2.sandbox import ImmutableSandboxedEnvironment

from agent_playground.services.engine.utils.json_path import (
    nest_inputs,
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
        "is_null",
        "is_not_null",
        "is_blank",
        "is_not_blank",
        "matches",
    }
)
UNARY_OPERATORS: Final = frozenset(
    {
        "is_empty",
        "is_not_empty",
        "is_null",
        "is_not_null",
        "is_blank",
        "is_not_blank",
    }
)
# A rendered template is always text, so it can never be null and a null
# renders as text; these checks only make sense on a plain reference.
NULL_CHECK_OPERATORS: Final = frozenset(
    {"is_null", "is_not_null", "is_blank", "is_not_blank"}
)
LOGICAL_OPERATORS: Final = frozenset({"and", "or"})
TEMPLATE_FORMATS: Final = frozenset({"mustache", "jinja2"})

MAX_BRANCHES: Final = 10
MAX_CONDITIONS_PER_BRANCH: Final = 20
MAX_REFERENCE_CHARS: Final = 100
MAX_LABEL_CHARS: Final = 100
MAX_LITERAL_CHARS: Final = 10_000
MAX_PATTERN_CHARS: Final = 500
MAX_TEMPLATE_CHARS: Final = 2_000
MAX_JSON_PARSE_CHARS: Final = 100_000
MAX_NUMBER_CHARS: Final = 100
REGEX_TIMEOUT_SECONDS: float = 0.5

BRANCH_ID_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,39}")
CONFIG_KEY_RE: Final = re.compile(r"[a-z][a-z0-9_]*")
_NUMBER_RE: Final = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")
_INT_RE: Final = re.compile(r"[+-]?\d+")
_MUSTACHE_VAR_RE: Final = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_JINJA_TAG_RE: Final = re.compile(r"\{\{(.*?)\}\}|\{%(.*?)%\}", re.DOTALL)
_JINJA_REF_RE: Final = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)"
)
_JINJA_KEYWORDS: Final = frozenset(
    {
        "and",
        "as",
        "elif",
        "else",
        "endfor",
        "endif",
        "false",
        "False",
        "for",
        "if",
        "in",
        "is",
        "none",
        "None",
        "not",
        "or",
        "true",
        "True",
    }
)
# Reads templates only. Rendering happens in the bounded worker process.
_JINJA_ENV: Final = ImmutableSandboxedEnvironment(
    autoescape=False,
    trim_blocks=False,
    lstrip_blocks=False,
)


class _ReferenceFinder(TrackingCodeGenerator):
    """Find undeclared names without computing any part of the template.

    ``meta.find_undeclared_variables`` runs the compiler, which computes constant
    expressions such as ``{{ 'a' * 1000 }}`` in this process, with no limit.
    """

    def __init__(self) -> None:
        super().__init__(_JINJA_ENV)
        self.optimizer = None

    def _output_child_to_const(
        self,
        node: nodes.Expr,
        frame: Frame,
        finalize: CodeGenerator._FinalizeInfo,
    ) -> str:
        raise nodes.Impossible()

    def visit_EvalContextModifier(
        self, node: nodes.EvalContextModifier, frame: Frame
    ) -> None:
        for option in node.options:
            self.visit(option.value, frame)
        frame.eval_ctx.volatile = True


def _resolve_template_format(
    cond: dict[str, Any], branch: dict[str, Any]
) -> str | None:
    fmt = cond.get("template_format")
    if fmt is None:
        fmt = branch.get("template_format")
    if isinstance(fmt, str) and fmt in TEMPLATE_FORMATS:
        return fmt
    return None


def _extract_mustache_refs(template: str) -> list[str]:
    refs: list[str] = []
    seen: set[str] = set()
    for match in _MUSTACHE_VAR_RE.finditer(template):
        ref = match.group(1).strip()
        if ref and ref not in seen:
            seen.add(ref)
            refs.append(ref)
    return refs


def _extract_jinja_refs(template: str) -> list[str]:
    try:
        parsed = _JINJA_ENV.parse(template)
    except TemplateError:
        return []
    finder = _ReferenceFinder()
    finder.visit(parsed)
    undeclared = finder.undeclared_identifiers
    if not undeclared:
        return []

    refs: list[str] = []
    seen: set[str] = set()
    for expr_match in _JINJA_TAG_RE.finditer(template):
        body = expr_match.group(1) or expr_match.group(2) or ""
        for ident_match in _JINJA_REF_RE.finditer(body):
            candidate = ident_match.group(1)
            root = candidate.split(".", 1)[0]
            if root in undeclared and root not in _JINJA_KEYWORDS:
                if candidate not in seen:
                    seen.add(candidate)
                    refs.append(candidate)
    for var in sorted(undeclared):
        if var not in seen and not any(r.startswith(f"{var}.") for r in refs):
            seen.add(var)
            refs.append(var)
    return refs


def extract_template_references(template: str, template_format: str) -> list[str]:
    """Extract ordered, unique variable references from a Mustache or Jinja2 template."""
    if template_format == "mustache":
        return _extract_mustache_refs(template)
    if template_format == "jinja2":
        return _extract_jinja_refs(template)
    return []


def _validate_template_operand(
    value: str, template_format: str, field_path: str
) -> tuple[list[str], list[str]]:
    """Validate a templated operand string and return (errors, extracted_refs)."""
    errors: list[str] = []
    if len(value) > MAX_TEMPLATE_CHARS:
        errors.append(
            f"{field_path}: template exceeds maximum length of {MAX_TEMPLATE_CHARS}"
        )
        return errors, []
    if template_format == "jinja2":
        try:
            _JINJA_ENV.parse(value)
        except TemplateError as exc:
            errors.append(f"{field_path}: invalid jinja2 template ({exc})")
            return errors, []
    extracted = extract_template_references(value, template_format)
    valid_refs: list[str] = []
    for ref in extracted:
        if len(ref) > MAX_REFERENCE_CHARS:
            errors.append(
                f"{field_path}: reference exceeds maximum length of "
                f"{MAX_REFERENCE_CHARS}"
            )
        else:
            valid_refs.append(ref)
    return errors, valid_refs


def _format_mustache_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def _print_missing_as_empty(template: str) -> str:
    """Apply ``default`` to each printed value.

    The bounded renderer fails when a template prints an undefined value, and a
    condition reads it as empty text. Delimiters, with their whitespace control,
    and trailing newlines stay as written: ``{{- q -}}`` becomes
    ``{{- ( q ) | default -}}``.
    """
    parts: list[str] = []
    start = 0
    for _, token, text in _JINJA_ENV.lex(template):
        # An empty ``{{ }}`` stays a syntax error: ``()`` would be a valid tuple.
        if token == "variable_end" and "".join(parts[start:]).strip():
            parts.insert(start, " (")
            parts.append(") | default ")
        # Reading the tokens drops the space that a "-" tag strips. After a "{"
        # that space is what separates the text from the tag.
        strips = text.startswith(("{{-", "{%-", "{#-"))
        if strips and parts and parts[-1].endswith("{"):
            parts.append(" ")
        parts.append(text)
        if token == "variable_begin":
            start = len(parts)
    # Reading the tokens also drops one trailing newline, if there is one.
    if template.endswith(("\n", "\r")):
        parts.append("\n")
    return "".join(parts)


def render_template_operand(
    template: str, inputs: dict[str, Any], template_format: str
) -> Any:
    """Render a Mustache or sandboxed Jinja2 operand template against node inputs.

    Jinja2 renders in a separate process with time, memory and size limits. Any
    template that cannot be rendered there raises ``ValueError``.
    """
    if template_format == "mustache":
        single = single_reference(template)
        if single is not None:
            return resolve_variable_or_none(single, inputs, MAX_JSON_PARSE_CHARS)

        def _replace(match: re.Match[str]) -> str:
            ref = match.group(1).strip()
            resolved = resolve_variable_or_none(ref, inputs, MAX_JSON_PARSE_CHARS)
            return _format_mustache_value(resolved)

        return _MUSTACHE_VAR_RE.sub(_replace, template)

    if template_format == "jinja2":
        nested = nest_inputs(inputs)
        context: dict[str, Any] = {**nested}
        for key, value in inputs.items():
            if "." not in key and key not in context:
                context[key] = value
        # Jinja2 reserves this name, and the renderer refuses it as an input.
        context.pop("self", None)

        from model_hub.utils.bounded_template_render import (
            NonSerializableContextError,
            render_jinja_bounded,
        )
        from model_hub.utils.prompt_sandbox import PromptRenderLimitError

        try:
            return render_jinja_bounded(_print_missing_as_empty(template), context)
        except PromptRenderLimitError as exc:
            # Also raised for any other error while rendering, such as reading
            # an attribute of a missing value.
            raise ValueError(
                "Invalid Jinja2 template: it failed to render or went over the "
                "render limits"
            ) from exc
        except NonSerializableContextError as exc:
            raise ValueError(
                f"Invalid Jinja2 template: unsupported input type {exc}"
            ) from exc
        except TemplateError as exc:
            raise ValueError(f"Invalid Jinja2 template: {exc}") from exc

    raise ValueError(f"Unsupported template_format: {template_format!r}")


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

        if "template_format" in branch and branch["template_format"] is not None:
            b_fmt = branch["template_format"]
            if not isinstance(b_fmt, str) or b_fmt not in TEMPLATE_FORMATS:
                errors.append(
                    f"{b_path}.template_format: must be one of "
                    f"{sorted(TEMPLATE_FORMATS)}"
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

            if "template_format" in cond and cond["template_format"] is not None:
                c_fmt = cond["template_format"]
                if not isinstance(c_fmt, str) or c_fmt not in TEMPLATE_FORMATS:
                    errors.append(
                        f"{c_path}.template_format: must be one of "
                        f"{sorted(TEMPLATE_FORMATS)}"
                    )
            template_format = _resolve_template_format(cond, branch)

            left = cond.get("left", "")
            if not isinstance(left, str):
                errors.append(f"{c_path}.left: must be a string")
            elif left:
                if template_format is not None:
                    t_errs, t_refs = _validate_template_operand(
                        left, template_format, f"{c_path}.left"
                    )
                    errors.extend(t_errs)
                    refs.extend(t_refs)
                else:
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
                    if op in NULL_CHECK_OPERATORS and template_format is not None:
                        errors.append(
                            f"{c_path}.operator: '{op}' needs a plain variable "
                            "reference, not a template"
                        )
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
                    if template_format is not None and isinstance(right, str):
                        t_errs, t_refs = _validate_template_operand(
                            right, template_format, f"{c_path}.right"
                        )
                        errors.extend(t_errs)
                        refs.extend(t_refs)
                    else:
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
                if template_format is not None and isinstance(cond["right"], str):
                    t_errs, t_refs = _validate_template_operand(
                        cond["right"], template_format, f"{c_path}.right"
                    )
                    errors.extend(t_errs)
                    refs.extend(t_refs)
                else:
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
            template_format = _resolve_template_format(cond, branch)
            left_val = cond.get("left")
            if template_format is not None and isinstance(left_val, str):
                for ref in extract_template_references(left_val, template_format):
                    if ref not in seen:
                        seen.add(ref)
                        refs.append(ref)
            else:
                left_ref = single_reference(left_val)
                if left_ref is not None and left_ref not in seen:
                    seen.add(left_ref)
                    refs.append(left_ref)
            op = cond.get("operator", "")
            if op is None:
                op = ""
            if isinstance(op, str) and op not in UNARY_OPERATORS and op != "matches":
                right_val = cond.get("right")
                if template_format is not None and isinstance(right_val, str):
                    for ref in extract_template_references(right_val, template_format):
                        if ref not in seen:
                            seen.add(ref)
                            refs.append(ref)
                else:
                    right_ref = single_reference(right_val)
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


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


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
    if operator == "is_null":
        return left is None
    if operator == "is_not_null":
        return left is not None
    if operator == "is_blank":
        return _is_blank(left)
    if operator == "is_not_blank":
        return not _is_blank(left)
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


def _eval_condition(
    cond: dict[str, Any],
    inputs: dict[str, Any],
    *,
    branch_template_format: str | None = None,
) -> bool:
    op: str = cond["operator"]
    template_format = cond.get("template_format")
    if template_format is None:
        template_format = branch_template_format
    if template_format not in TEMPLATE_FORMATS:
        template_format = None

    raw_left = cond.get("left")
    if template_format is not None and isinstance(raw_left, str):
        left_val = render_template_operand(raw_left, inputs, template_format)
    else:
        left_ref = single_reference(raw_left)
        left_val = (
            resolve_variable_or_none(left_ref, inputs, MAX_JSON_PARSE_CHARS)
            if left_ref is not None
            else None
        )

    if op in UNARY_OPERATORS:
        right_val: Any = None
    else:
        raw_right = cond.get("right")
        if (
            template_format is not None
            and op != "matches"
            and isinstance(raw_right, str)
        ):
            right_val = render_template_operand(raw_right, inputs, template_format)
        else:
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
        branch_fmt = branch.get("template_format")
        results = (
            _eval_condition(cond, inputs, branch_template_format=branch_fmt)
            for cond in conditions
        )
        matched = any(results) if logical_op == "or" else all(results)
        if matched:
            return str(branch["id"])
    return ELSE_BRANCH_ID
