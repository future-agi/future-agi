"""Parse custom code evaluation ``evaluate(...)`` signatures into static params.

Every named parameter of ``evaluate`` is a row variable that can be mapped to a
column, except one that is not ``input``/``output``/``expected`` and has a
literal default of type int, float, bool or str (for example
``max_words_length=100``). Those become ``function_params_schema`` entries that
callers set once per binding instead of mapping them to a column.

``required_keys`` is never derived here: shared mapping validators read it, and
the picker already live-parses mapping rows from the code.
"""

from __future__ import annotations

import ast
import json
import math
import re
from collections.abc import Container
from dataclasses import dataclass, field
from typing import Any

STANDARD_MAPPING_VARS: frozenset[str] = frozenset({"input", "output", "expected"})
RESERVED_CODE_PARAMS: frozenset[str] = frozenset({"context", "self", "cls"})

_JS_EVALUATE_RE = re.compile(r"\bfunction\s+evaluate\s*\(\s*\{([\s\S]*?)\}\s*\)")
_JS_BLOCK_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_JS_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")

_NO_DEFAULT = object()


@dataclass(frozen=True)
class EvaluateSignature:
    """Parsed ``evaluate(...)`` signature.

    ``mapping_vars`` are row variables (mapped to columns). ``config_params``
    maps a static parameter name to its literal default. ``accepts_extra`` is
    true when the signature takes ``**kwargs`` (Python) or ``...rest`` (JS).
    ``optional_vars`` maps each row variable that has a default to whether that
    default is a value, not ``None``/``null``.
    """

    mapping_vars: list[str] = field(default_factory=list)
    config_params: dict[str, Any] = field(default_factory=dict)
    accepts_extra: bool = False
    optional_vars: dict[str, bool] = field(default_factory=dict)

    @property
    def names(self) -> set[str]:
        return set(self.mapping_vars) | set(self.config_params)


def _is_static_default(value: Any) -> bool:
    if isinstance(value, bool | int | str):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _classify(
    name: str,
    default: Any,
    mapping_vars: list[str],
    config_params: dict[str, Any],
) -> None:
    if (
        name not in STANDARD_MAPPING_VARS
        and default is not _NO_DEFAULT
        and _is_static_default(default)
    ):
        config_params[name] = default
    else:
        mapping_vars.append(name)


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


def _parse_js_default(raw: str) -> Any:
    text = raw.strip()
    if text == "true":
        return True
    if text == "false":
        return False
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        try:
            value = ast.literal_eval(text)
        except (SyntaxError, ValueError):
            return _NO_DEFAULT
        return value if isinstance(value, str) else _NO_DEFAULT
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return _NO_DEFAULT
    if isinstance(value, int | float) and not isinstance(value, bool):
        return value
    return _NO_DEFAULT


def _python_evaluate(code: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    for node in tree.body:
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name == "evaluate"
        ):
            return node
    return None


def _parse_python_evaluate(code: str) -> EvaluateSignature | None:
    fn = _python_evaluate(code)
    if fn is None:
        return None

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
    config_params: dict[str, Any] = {}
    optional_vars: dict[str, bool] = {}
    seen: set[str] = set()
    for name, default_node in ordered:
        if not name or name in RESERVED_CODE_PARAMS or name in seen:
            continue
        seen.add(name)
        default: Any = _NO_DEFAULT
        if default_node is not None:
            try:
                default = ast.literal_eval(default_node)
            except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                default = _NO_DEFAULT
        _classify(name, default, mapping_vars, config_params)
        if default_node is not None and name not in config_params:
            optional_vars[name] = default is not None
    return EvaluateSignature(
        mapping_vars=mapping_vars,
        config_params=config_params,
        accepts_extra=args.kwarg is not None,
        optional_vars=optional_vars,
    )


def _parse_javascript_evaluate(code: str) -> EvaluateSignature | None:
    match = _JS_EVALUATE_RE.search(code)
    if not match:
        return None
    raw = _JS_LINE_COMMENT_RE.sub("", _JS_BLOCK_COMMENT_RE.sub("", match.group(1)))
    mapping_vars: list[str] = []
    config_params: dict[str, Any] = {}
    optional_vars: dict[str, bool] = {}
    seen: set[str] = set()
    accepts_extra = False
    for part in _split_top_level_commas(raw):
        token = part.strip()
        if not token:
            continue
        if token.startswith("..."):
            accepts_extra = True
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
        default = _parse_js_default(right) if has_eq else _NO_DEFAULT
        _classify(name, default, mapping_vars, config_params)
        if has_eq and name not in config_params:
            optional_vars[name] = right.strip() not in ("null", "undefined")
    return EvaluateSignature(
        mapping_vars=mapping_vars,
        config_params=config_params,
        accepts_extra=accepts_extra,
        optional_vars=optional_vars,
    )


def parse_evaluate_signature(
    code: str | None, language: str | None = "python"
) -> EvaluateSignature | None:
    """Parse ``evaluate(...)``; ``None`` when the code has no parseable one."""
    if not isinstance(code, str) or not code.strip():
        return None
    lang = (language or "python").strip().lower()
    if lang == "python":
        return _parse_python_evaluate(code)
    if lang == "javascript":
        return _parse_javascript_evaluate(code)
    return None


def _reads_other_inputs(
    code: str, language: str | None, signature: EvaluateSignature
) -> bool:
    """Whether the code can read a value its named row variables don't hold:
    the row's ``context``, or an extra key through ``**kwargs``/``...rest``."""
    if (language or "python").strip().lower() != "python":
        return signature.accepts_extra or bool(re.search(r"\bcontext\b", code))
    fn = _python_evaluate(code)
    if fn is None:
        return True
    others = {"context"}
    others.update(arg.arg for arg in (fn.args.vararg, fn.args.kwarg) if arg)
    return any(
        isinstance(node, ast.Name) and node.id in others
        for statement in fn.body
        for node in ast.walk(statement)
    )


def inputs_left_unmapped(
    code: str | None, language: str | None, provided: Container[str]
) -> list[str]:
    """The row variables of ``evaluate(...)`` that ``provided`` must name and
    does not.

    A run hands an unmapped variable to the code as an empty value. So every row
    variable without a default is required, whether or not the code also takes
    ``context`` or extra keys. ``expected`` can be empty by the starter code's own
    contract, so it is required only when it is the one variable.

    Code whose variables all have a default is refused only when it would judge
    nothing: none is provided, each default is empty, and it reads nothing else.
    """
    signature = parse_evaluate_signature(code, language)
    if signature is None or not isinstance(code, str):
        return []
    names = signature.mapping_vars
    missing = [
        name
        for name in names
        if name not in provided
        and name not in signature.optional_vars
        and (name != "expected" or names == ["expected"])
    ]
    if missing:
        return missing
    if (
        any(name in provided for name in names)
        or any(signature.optional_vars.values())
        or _reads_other_inputs(code, language, signature)
    ):
        return []
    return names


def build_function_params_schema(
    config_params: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Build a ``function_params_schema`` dict compatible with ``normalize_function_params``."""
    schema: dict[str, dict[str, Any]] = {}
    for name, default in config_params.items():
        if isinstance(default, bool):
            field_type = "boolean"
        elif isinstance(default, int):
            field_type = "integer"
        elif isinstance(default, float):
            field_type = "number"
        else:
            field_type = "string"
        schema[name] = {"type": field_type, "default": default}
    return schema


def derive_function_params_schema(
    code: str | None,
    language: str | None = "python",
    stored_schema: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]] | None:
    """Return the ``function_params_schema`` a custom code eval should store.

    Returns ``None`` when ``evaluate(...)`` cannot be parsed, so callers keep
    whatever is stored. Otherwise the result holds the derived static params
    (keeping extra metadata, such as a description, from the stored entry).
    Other stored entries are kept while the code still declares their name,
    or for any name when the signature takes ``**kwargs``/``...rest``. Only an
    entry the code can no longer accept is dropped, because passing it would
    make ``evaluate`` fail with an unexpected argument.
    """
    signature = parse_evaluate_signature(code, language)
    if signature is None:
        return None
    stored = stored_schema if isinstance(stored_schema, dict) else {}
    derived = build_function_params_schema(signature.config_params)
    names = signature.names
    result: dict[str, dict[str, Any]] = {}
    for name, entry in stored.items():
        if name in derived:
            continue
        if name in names or signature.accepts_extra:
            result[name] = entry
    for name, entry in derived.items():
        previous = stored.get(name)
        merged = dict(previous) if isinstance(previous, dict) else {}
        merged.pop("required", None)
        merged.pop("nullable", None)
        merged.update(entry)
        result[name] = merged
    return result
