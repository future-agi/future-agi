"""Standalone Jinja2 immutable prompt sandbox with bounded allocation guards.

This module intentionally has ZERO Django imports so it can be loaded directly
inside an isolated template-render worker subprocess without booting Django.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import update_wrapper
from typing import Any

from jinja2 import Environment, Undefined, nodes, pass_environment, pass_eval_context
from jinja2.compiler import CodeGenerator, Frame, optimizeconst
from jinja2.filters import (
    do_center,
    do_format,
    do_indent,
    do_join,
    do_replace,
    do_truncate,
    do_wordwrap,
    make_attrgetter,
)
from jinja2.nodes import EvalContext
from jinja2.runtime import Context
from jinja2.sandbox import (
    ImmutableSandboxedEnvironment,
    SandboxedFormatter,
    SecurityError,
)
from markupsafe import EscapeFormatter, Markup, soft_str

DEFAULT_MAX_JINJA_RENDER_CHARS = 1_000_000
DEFAULT_MAX_JINJA_RANGE = 10_000
DEFAULT_MAX_JINJA_LOOP_ITERATIONS = 50_000

# Values whose size grows with "+" and "*" in a template.
_SIZED_VALUE_TYPES = (str, bytes, bytearray, list, tuple)
# The part of a printf-style conversion after "%" and any "(key)":
# flags, width, precision, length modifier and conversion character.
_PRINTF_CONVERSION = re.compile(
    r"[-+ #0]*(\*|[0-9]+)?(?:\.(\*|[0-9]*))?[hlL]?(.?)", re.DOTALL
)
_FORMAT_SPEC_NUMBER = re.compile(r"\d+")


class JsonStr(dict):
    """Dict subclass that renders as its original JSON string via str()/Jinja.

    Allows ``{{col.key}}`` via dict attribute access while ``{{col}}`` outputs
    the raw JSON.
    """

    def __init__(self, data: Any, raw: str) -> None:
        super().__init__(data)
        self._raw = raw

    def __str__(self) -> str:
        return self._raw


class PromptRenderLimitError(ValueError):
    """Raised when a prompt template exceeds output, memory, or time limits."""

    def __init__(self, limit: int = DEFAULT_MAX_JINJA_RENDER_CHARS) -> None:
        super().__init__(f"Prompt exceeds {limit} characters.")


# At most this many missing names, each cut to this length, are reported.
MAX_UNRESOLVED_NAMES = 20
MAX_UNRESOLVED_NAME_CHARS = 100


class UnresolvedTemplateNamesError(ValueError):
    """A strict render printed or used a name the variables do not define.

    ``names`` are template identifiers (the missing names), never values.
    """

    def __init__(self, names: Iterable[str]) -> None:
        self.names = clean_unresolved_names(names)
        super().__init__("Template uses undefined names: " + ", ".join(self.names))


def clean_unresolved_names(names: Iterable[Any]) -> list[str]:
    """Unique names in first-seen order, capped in count and length."""
    cleaned: list[str] = []
    for name in names:
        if not isinstance(name, str) or not name:
            continue
        name = name[:MAX_UNRESOLVED_NAME_CHARS]
        if name not in cleaned:
            cleaned.append(name)
        if len(cleaned) >= MAX_UNRESOLVED_NAMES:
            break
    return cleaned


_unresolved_names: ContextVar[list[str] | None] = ContextVar(
    "_unresolved_names", default=None
)


class RecordingUndefined(Undefined):
    """Undefined for strict renders: using a missing value records its name.

    Printing it, iterating it, taking its length or any operation that plain
    ``Undefined`` refuses records the name and lets the render go on, so one
    render reports every missing name; the caller then refuses the output.
    ``is defined``, ``| default`` and ``{% if name %}`` (false) still work,
    so optional values stay optional.
    """

    __slots__ = ()

    def _record(self) -> None:
        names = _unresolved_names.get()
        if names is None:
            return
        name = self._undefined_name
        names.append(name if isinstance(name, str) else "")

    def _fail_with_undefined_error(self, *args: Any, **kwargs: Any) -> Any:
        if _unresolved_names.get() is None:
            return super()._fail_with_undefined_error(*args, **kwargs)
        self._record()
        return self

    __add__ = __radd__ = __sub__ = __rsub__ = _fail_with_undefined_error
    __mul__ = __rmul__ = __div__ = __rdiv__ = _fail_with_undefined_error
    __truediv__ = __rtruediv__ = _fail_with_undefined_error
    __floordiv__ = __rfloordiv__ = _fail_with_undefined_error
    __mod__ = __rmod__ = _fail_with_undefined_error
    __pos__ = __neg__ = _fail_with_undefined_error
    __call__ = __getitem__ = _fail_with_undefined_error
    __lt__ = __le__ = __gt__ = __ge__ = _fail_with_undefined_error
    __int__ = __float__ = __complex__ = _fail_with_undefined_error
    __pow__ = __rpow__ = _fail_with_undefined_error

    def __str__(self) -> str:
        self._record()
        return ""

    def __iter__(self) -> Any:
        self._record()
        yield from ()

    def __len__(self) -> int:
        self._record()
        return 0


@dataclass
class _RenderBudget:
    max_iterations: int
    max_render_chars: int
    deadline: float | None = None
    iterations: int = 0

    def step(self) -> None:
        self.iterations += 1
        if self.iterations > self.max_iterations:
            raise PromptRenderLimitError(self.max_render_chars)
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise PromptRenderLimitError(self.max_render_chars)


_active_render_budget: ContextVar[_RenderBudget | None] = ContextVar(
    "_active_render_budget", default=None
)


def _check_render_budget() -> None:
    budget = _active_render_budget.get()
    if budget is not None:
        budget.step()


def _text_size(value: Any) -> int:
    return len(value) if isinstance(value, str) else len(soft_str(value))


def _check_render_size(size: int, limit: int) -> None:
    if size > limit:
        raise PromptRenderLimitError(limit)


def _check_render_size_text(digits: str, limit: int) -> None:
    """Check a width or precision written as digits in a format string."""
    digits = digits.lstrip("0")
    if len(digits) > len(str(limit)):
        raise PromptRenderLimitError(limit)
    _check_render_size(int(digits or "0"), limit)


def _check_printf_widths(template: str, values: Any, limit: int) -> None:
    """Keep printf-style widths and precisions within the render limit."""
    args = values if isinstance(values, tuple) else (values,)
    arg_index = 0
    start = template.find("%")
    while start >= 0:
        position = start + 1
        if template.startswith("(", position):
            depth = 0
            while position < len(template):
                if template[position] == "(":
                    depth += 1
                elif template[position] == ")":
                    depth -= 1
                position += 1
                if not depth:
                    break
        match = _PRINTF_CONVERSION.match(template, position)
        if match is None:
            return
        width, precision, conversion = match.groups()
        for size in (width, precision):
            if size == "*":
                star_value = args[arg_index] if arg_index < len(args) else None
                if isinstance(star_value, int):
                    _check_render_size(abs(star_value), limit)
                arg_index += 1
            elif size:
                _check_render_size_text(size, limit)
        if conversion != "%":
            arg_index += 1
        start = template.find("%", match.end())


def _measured_size(value: Any, limit: int) -> int:
    """Text size of a value, counting container items recursively up to limit."""
    total = 0
    steps = 0
    stack: list[tuple[Any, bool]] = [(value, True)]
    while stack:
        item, top = stack.pop()
        steps += 1
        if total > limit or steps > 2 * limit + 2:
            return limit + 1
        if isinstance(item, str):
            total += len(item) if top else max(1, len(item))
        elif isinstance(getattr(item, "_raw", None), str):
            size = len(item._raw)
            total += size if top else max(1, size)
        elif isinstance(item, (bytes, bytearray)):
            total += len(item) if top else max(1, len(item))
        elif isinstance(item, int):
            bits = item.bit_length()
            total += len(str(item)) if bits <= 64 else bits * 30103 // 100000 + 2
        elif isinstance(item, (list, tuple, set, frozenset)):
            if item:
                stack.extend((child, False) for child in item)
            elif not top:
                total += 1
        elif isinstance(item, dict):
            if item:
                for key, child in item.items():
                    stack.append((key, False))
                    stack.append((child, False))
            elif not top:
                total += 1
        elif not top:
            total += 1
    return total


def _env_limit(environment: Environment) -> int:
    return getattr(environment, "max_render_chars", DEFAULT_MAX_JINJA_RENDER_CHARS)


@pass_environment
def _bounded_format_filter(
    environment: Environment, value: Any, *args: Any, **kwargs: Any
) -> str:
    _check_printf_widths(soft_str(value), kwargs or args, _env_limit(environment))
    return do_format(value, *args, **kwargs)


class _BoundedFormatter(SandboxedFormatter):
    """Sandboxed str.format with widths and precisions within the limit."""

    def __init__(self, env: Environment, limit: int, **kwargs: Any) -> None:
        super().__init__(env, **kwargs)
        self._limit = limit

    def format_field(self, value: Any, format_spec: str) -> Any:
        for digits in _FORMAT_SPEC_NUMBER.findall(str(format_spec)):
            _check_render_size_text(digits, self._limit)
        return super().format_field(value, format_spec)


class _BoundedEscapeFormatter(_BoundedFormatter, EscapeFormatter):
    pass


def _check_width(width: Any, limit: int) -> None:
    if isinstance(width, int):
        _check_render_size(width, limit)


@pass_eval_context
def _bounded_replace(
    eval_ctx: EvalContext, s: Any, old: Any, new: Any, count: Any = None
) -> Any:
    limit = _env_limit(eval_ctx.environment)
    text, target, other = soft_str(s), soft_str(old), soft_str(new)
    matches = text.count(target) if target else len(text) + 1
    if isinstance(count, int) and count >= 0:
        matches = min(matches, count)
    scale = 6 if eval_ctx.autoescape or eval_ctx.volatile else 1
    growth = matches * max(0, len(other) - len(target))
    _check_render_size(scale * (len(text) + growth), limit)
    return do_replace(eval_ctx, s, old, new, count)


@pass_environment
def _bounded_center(environment: Environment, value: Any, width: Any = 80) -> str:
    _check_width(width, _env_limit(environment))
    return do_center(value, width)


@pass_environment
def _bounded_indent(
    environment: Environment, s: Any, width: Any = 4, *args: Any, **kwargs: Any
) -> Any:
    limit = _env_limit(environment)
    text = soft_str(s)
    pad = width if isinstance(width, int) else _text_size(width)
    _check_render_size(len(text) + max(pad, 0) * (text.count("\n") + 1), limit)
    return do_indent(s, width, *args, **kwargs)


@pass_environment
def _bounded_wordwrap(
    environment: Environment,
    s: Any,
    width: Any = 79,
    break_long_words: bool = True,
    wrapstring: Any = None,
    break_on_hyphens: bool = True,
) -> str:
    limit = _env_limit(environment)
    _check_width(width, limit)
    text = soft_str(s)
    separator = environment.newline_sequence if wrapstring is None else wrapstring
    step = width if isinstance(width, int) and width > 0 else 1
    lines = len(text) // step + text.count("\n") + 1
    _check_render_size(len(text) + lines * _text_size(separator), limit)
    return do_wordwrap(
        environment, s, width, break_long_words, wrapstring, break_on_hyphens
    )


@pass_environment
def _bounded_truncate(
    environment: Environment,
    s: Any,
    length: Any = 255,
    killwords: bool = False,
    end: Any = "...",
    leeway: Any = None,
) -> str:
    limit = _env_limit(environment)
    _check_width(length, limit)
    _check_render_size(_text_size(end), limit)
    return do_truncate(environment, s, length, killwords, end, leeway)


@pass_eval_context
def _bounded_join(
    eval_ctx: EvalContext, value: Any, d: Any = "", attribute: Any = None
) -> Any:
    limit = _env_limit(eval_ctx.environment)
    getter: Callable[[Any], Any] = (
        (lambda item: item)
        if attribute is None
        else make_attrgetter(eval_ctx.environment, attribute)
    )
    separator = _text_size(d)
    items: list[Any] = []
    total = 0
    for item in value:
        items.append(item)
        total += _measured_size(getter(item), limit) + separator
        _check_render_size(total, limit)
    return do_join(eval_ctx, items, d, attribute)


class _BoundedCodeGenerator(CodeGenerator):
    """Checks the size of "~" joins, printed values, and per-render loop budgets."""

    def blockvisit(self, nodes_list: Iterable[nodes.Node], frame: Frame) -> None:
        if frame.loop_frame:
            self.writeline("environment.check_render_budget()")
        super().blockvisit(nodes_list, frame)

    def _output_child_pre(
        self,
        node: nodes.Expr,
        frame: Frame,
        finalize: CodeGenerator._FinalizeInfo,
    ) -> None:
        if frame.eval_ctx.volatile:
            convert = "(escape if context.eval_ctx.autoescape else str)"
        elif frame.eval_ctx.autoescape:
            convert = "escape"
        else:
            convert = "str"
        self.write(f"environment.bounded_text({convert}, ")
        if finalize.src is not None:
            self.write(finalize.src)

    @optimizeconst
    def visit_Concat(self, node: nodes.Concat, frame: Frame) -> None:
        if frame.eval_ctx.volatile:
            join = "(markup_join if context.eval_ctx.volatile else str_join)"
        elif frame.eval_ctx.autoescape:
            join = "markup_join"
        else:
            join = "str_join"
        self.write(f"environment.bounded_join({join}, (")
        for part in node.nodes:
            self.visit(part, frame)
            self.write(", ")
        self.write("))")


class PromptSandbox(ImmutableSandboxedEnvironment):
    """Immutable Jinja2 sandbox with bounded value sizes and no lipsum global."""

    intercepted_binops = frozenset({"*", "+", "%"})
    code_generator_class = _BoundedCodeGenerator

    def __init__(
        self,
        *args: Any,
        max_render_chars: int = DEFAULT_MAX_JINJA_RENDER_CHARS,
        max_range: int = DEFAULT_MAX_JINJA_RANGE,
        max_loop_iterations: int = DEFAULT_MAX_JINJA_LOOP_ITERATIONS,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.max_render_chars = max_render_chars
        self.max_range = max_range
        self.max_loop_iterations = max_loop_iterations
        self.globals.pop("lipsum", None)
        self.globals["range"] = self._bounded_range
        self.filters["format"] = _bounded_format_filter
        self.filters["replace"] = _bounded_replace
        self.filters["center"] = _bounded_center
        self.filters["indent"] = _bounded_indent
        self.filters["wordwrap"] = _bounded_wordwrap
        self.filters["truncate"] = _bounded_truncate
        self.filters["join"] = _bounded_join
        self.concat = self._bounded_concat  # type: ignore[method-assign]

    def check_render_budget(self) -> None:
        _check_render_budget()

    def _bounded_range(self, *args: Any) -> Iterable[int]:
        rng = range(*args)
        if len(rng) > self.max_range:
            raise PromptRenderLimitError(self.max_render_chars)
        _check_render_budget()

        def _iter_bounded() -> Iterable[int]:
            for value in rng:
                _check_render_budget()
                yield value

        return _iter_bounded()

    def _bounded_concat(self, parts: Iterable[str]) -> str:
        collected: list[str] = []
        total = 0
        limit = self.max_render_chars
        for part in parts:
            collected.append(part)
            total += len(part)
            _check_render_size(total, limit)
        return "".join(collected)

    def bounded_join(
        self, join: Callable[[Iterable[Any]], Any], parts: tuple[Any, ...]
    ) -> Any:
        limit = self.max_render_chars
        _check_render_size(sum(_measured_size(part, limit) for part in parts), limit)
        return join(parts)

    def bounded_text(self, convert: Callable[[Any], str], value: Any) -> str:
        limit = self.max_render_chars
        _check_render_size(_measured_size(value, limit), limit)
        return convert(value)

    def call_binop(self, context: Context, operator: str, left: Any, right: Any) -> Any:
        limit = self.max_render_chars
        if operator == "*":
            value, count = left, right
            if isinstance(right, _SIZED_VALUE_TYPES):
                value, count = right, left
            if isinstance(value, _SIZED_VALUE_TYPES) and isinstance(count, int):
                _check_render_size(_measured_size(value, limit) * count, limit)
        elif operator == "+":
            if all(isinstance(side, _SIZED_VALUE_TYPES) for side in (left, right)):
                _check_render_size(
                    _measured_size(left, limit) + _measured_size(right, limit), limit
                )
        elif operator == "%" and isinstance(left, str):
            _check_printf_widths(left, right, limit)
        elif operator == "%" and isinstance(left, (bytes, bytearray)):
            _check_printf_widths(left.decode("latin-1"), right, limit)
        return super().call_binop(context, operator, left, right)

    def wrap_str_format(self, value: Any) -> Callable[..., str] | None:
        if super().wrap_str_format(value) is None:
            return None
        template: str = value.__self__
        limit = self.max_render_chars
        formatter = (
            _BoundedEscapeFormatter(self, limit, escape=template.escape)
            if isinstance(template, Markup)
            else _BoundedFormatter(self, limit)
        )
        is_format_map = value.__name__ == "format_map"

        def wrapper(*args: Any, **kwargs: Any) -> str:
            if not is_format_map:
                return type(template)(formatter.vformat(template, args, kwargs))
            if kwargs or len(args) != 1:
                raise TypeError("format_map() takes exactly one argument")
            return type(template)(formatter.vformat(template, (), args[0]))

        return update_wrapper(wrapper, value)


def render_in_sandbox(
    template_str: str,
    variables: dict[str, Any],
    *,
    max_render_chars: int = DEFAULT_MAX_JINJA_RENDER_CHARS,
    max_range: int = DEFAULT_MAX_JINJA_RANGE,
    max_loop_iterations: int = DEFAULT_MAX_JINJA_LOOP_ITERATIONS,
    timeout_seconds: float | None = None,
    strict: bool = False,
) -> str:
    """Compile and stream-render a Jinja2 template inside PromptSandbox.

    With ``strict``, a missing name that the template prints or uses raises
    ``UnresolvedTemplateNamesError`` naming every such name, instead of
    rendering as an empty string.
    """
    if timeout_seconds is not None and timeout_seconds <= 0:
        raise PromptRenderLimitError(max_render_chars)
    env_kwargs: dict[str, Any] = {}
    if strict:
        env_kwargs["undefined"] = RecordingUndefined
    env = PromptSandbox(
        max_render_chars=max_render_chars,
        max_range=max_range,
        max_loop_iterations=max_loop_iterations,
        **env_kwargs,
    )
    deadline = (
        time.monotonic() + timeout_seconds if timeout_seconds is not None else None
    )
    budget_token = _active_render_budget.set(
        _RenderBudget(
            max_iterations=max_loop_iterations,
            max_render_chars=max_render_chars,
            deadline=deadline,
        )
    )
    unresolved: list[str] | None = [] if strict else None
    names_token = _unresolved_names.set(unresolved)
    remaining = max_render_chars
    chunks: list[str] = []
    try:
        for chunk in env.from_string(template_str).generate(**variables):
            _check_render_budget()
            if len(chunk) > remaining:
                raise PromptRenderLimitError(max_render_chars)
            if chunk:
                remaining -= len(chunk)
                chunks.append(chunk)
    except (PromptRenderLimitError, SecurityError):
        raise
    except Exception:
        # An operation on a missing value can fail later in the render (an
        # undefined passed to a filter, say); report the missing name.
        if unresolved:
            raise UnresolvedTemplateNamesError(unresolved) from None
        raise
    finally:
        _unresolved_names.reset(names_token)
        _active_render_budget.reset(budget_token)
    if unresolved:
        raise UnresolvedTemplateNamesError(unresolved)
    return "".join(chunks)


__all__ = [
    "DEFAULT_MAX_JINJA_LOOP_ITERATIONS",
    "DEFAULT_MAX_JINJA_RANGE",
    "DEFAULT_MAX_JINJA_RENDER_CHARS",
    "JsonStr",
    "PromptRenderLimitError",
    "PromptSandbox",
    "RecordingUndefined",
    "SecurityError",
    "UnresolvedTemplateNamesError",
    "clean_unresolved_names",
    "render_in_sandbox",
]
