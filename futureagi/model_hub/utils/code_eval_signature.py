"""Parse custom code evaluation ``evaluate(...)`` signatures into mapping keys and config params.

Standard row-derived mapping variables (``input``, ``output``, ``expected``) become
``required_keys``; all other named parameters become entries in
``function_params_schema`` so callers bind them once as static parameters instead of
mapping them to dataset columns.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Sequence
from typing import Any

STANDARD_MAPPING_VARS: frozenset[str] = frozenset({"input", "output", "expected"})
RESERVED_CODE_PARAMS: frozenset[str] = frozenset({"context", "self", "cls"})

_JS_EVALUATE_RE = re.compile(r"\bfunction\s+evaluate\s*\(\s*\{([\s\S]*?)\}\s*\)")
_JS_BLOCK_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_JS_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")


def _split_top_level_commas(raw: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    buf: list[str] = []
    in_quote: str | None = None
    escaped = False
    for ch in raw:
        if in_quote is not None:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            buf.append(ch)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}" and depth > 0:
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf)
    if tail.strip():
        parts.append(tail)
    return parts


def _parse_js_default(raw: str) -> tuple[Any, bool]:
    text = raw.strip()
    if not text:
        return None, False
    if text == "null":
        return None, True
    if text == "true":
        return True, True
    if text == "false":
        return False, True
    if (text.startswith('"') and text.endswith('"')) or (
        text.startswith("'") and text.endswith("'")
    ):
        try:
            return ast.literal_eval(text), True
        except (SyntaxError, ValueError):
            return text[1:-1], True
    try:
        val = json.loads(text)
    except (ValueError, TypeError):
        return None, True
    if isinstance(val, (int, float, bool, str, list, dict)) or val is None:
        return val, True
    return None, True


def _parse_python_evaluate(
    code: str,
) -> tuple[list[str], list[tuple[str, Any, bool]]]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return [], []

    fn: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for node in tree.body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "evaluate"
        ):
            fn = node
            break
    if fn is None:
        return [], []

    args = fn.args
    positional = list(args.posonlyargs) + list(args.args)
    pos_defaults = list(args.defaults)
    pos_default_offset = len(positional) - len(pos_defaults)

    ordered: list[tuple[str, ast.expr | None]] = []
    for idx, arg in enumerate(positional):
        default_node = (
            pos_defaults[idx - pos_default_offset]
            if idx >= pos_default_offset
            else None
        )
        ordered.append((arg.arg, default_node))

    for arg, default_node in zip(args.kwonlyargs, args.kw_defaults, strict=False):
        ordered.append((arg.arg, default_node))

    mapping_vars: list[str] = []
    config_params: list[tuple[str, Any, bool]] = []
    seen: set[str] = set()
    for name, default_node in ordered:
        if not name or name in RESERVED_CODE_PARAMS or name in seen:
            continue
        seen.add(name)
        if name in STANDARD_MAPPING_VARS:
            mapping_vars.append(name)
            continue
        if default_node is None:
            config_params.append((name, None, False))
        else:
            try:
                default_val = ast.literal_eval(default_node)
            except (ValueError, TypeError, SyntaxError):
                default_val = None
            config_params.append((name, default_val, True))
    return mapping_vars, config_params


def _parse_javascript_evaluate(
    code: str,
) -> tuple[list[str], list[tuple[str, Any, bool]]]:
    match = _JS_EVALUATE_RE.search(code)
    if not match:
        return [], []
    raw = _JS_LINE_COMMENT_RE.sub("", _JS_BLOCK_COMMENT_RE.sub("", match.group(1)))
    mapping_vars: list[str] = []
    config_params: list[tuple[str, Any, bool]] = []
    seen: set[str] = set()
    for part in _split_top_level_commas(raw):
        token = part.strip()
        if not token or token.startswith("..."):
            continue
        left, has_eq, right = token.partition("=")
        name = left.split(":", 1)[0].strip()
        if (
            not name
            or not _IDENT_RE.match(name)
            or name in RESERVED_CODE_PARAMS
            or name in seen
        ):
            continue
        seen.add(name)
        if name in STANDARD_MAPPING_VARS:
            mapping_vars.append(name)
            continue
        if has_eq:
            default_val, has_default = _parse_js_default(right)
            config_params.append((name, default_val, has_default))
        else:
            config_params.append((name, None, False))
    return mapping_vars, config_params


def parse_evaluate_params(
    code: str | None, language: str | None = "python"
) -> tuple[list[str], list[tuple[str, Any, bool]]]:
    """Split an ``evaluate(...)`` signature into ``(mapping_vars, config_params)``."""
    if not isinstance(code, str) or not code.strip():
        return [], []
    lang = (language or "python").strip().lower()
    if lang == "python":
        return _parse_python_evaluate(code)
    if lang == "javascript":
        return _parse_javascript_evaluate(code)
    return [], []


def build_function_params_schema(
    config_params: Sequence[tuple[str, Any, bool]],
) -> dict[str, dict[str, Any]]:
    """Build a ``function_params_schema`` dict compatible with ``normalize_function_params``."""
    schema: dict[str, dict[str, Any]] = {}
    for name, default_val, has_default in config_params:
        entry: dict[str, Any] = {}
        if has_default:
            entry["default"] = default_val
            if default_val is None:
                entry["nullable"] = True
            elif isinstance(default_val, bool):
                entry["type"] = "boolean"
            elif isinstance(default_val, int):
                entry["type"] = "integer"
            elif isinstance(default_val, float):
                entry["type"] = "number"
            elif isinstance(default_val, str):
                entry["type"] = "string"
        else:
            entry["default"] = None
            entry["required"] = True
        schema[name] = entry
    return schema


def derive_code_eval_signature(
    code: str | None, language: str | None = "python"
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Return ``(required_keys, function_params_schema)`` for a custom code eval."""
    mapping_vars, config_params = parse_evaluate_params(code, language)
    return mapping_vars, build_function_params_schema(config_params)
