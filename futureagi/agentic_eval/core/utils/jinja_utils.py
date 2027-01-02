"""Shared helpers for Jinja-based prompt rendering across evaluators."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

import jinja2
import jinja2.meta
import jinja2.nodes
from jinja2.sandbox import SandboxedEnvironment
from jinja2.visitor import NodeTransformer
from markupsafe import Markup

# ``{{ ... }}`` placeholder; group 1 is the inner text.
PLACEHOLDER_PATTERN = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")

SPACED_FIELD_PREFIX = "fi_spaced_field_"
_PROBE_PREFIX = "fi_spaced_probe_"

# Line breaks Jinja normalizes in template text.
_NEWLINES = re.compile(r"\r\n|\r|\n")

# Used to tokenize templates when the caller does not pass its environment.
_DEFAULT_ENV = jinja2.Environment()


def nest_dotted_value(container: dict, parts: list[str], value: Any) -> None:
    """Nest ``value`` at ``parts`` path; numeric components become list indices.

    Jinja parses ``{{spans.0.kind}}`` as ``spans[0].kind``, so ``spans`` must
    be a list. e.g. ``["spans", "0", "kind"], "X"`` → ``{"spans": [{"kind": "X"}]}``.
    """
    target: Any = container

    # Walk every component except the leaf. Each iteration descends one
    # level, creating the right type of child container on the way down.
    for i, part in enumerate(parts[:-1]):
        # The CHILD container's type is decided by the NEXT component
        # (not the current one): numeric next → list, word next → dict.
        # That's because the next component is what will index into the
        # child we're about to create.
        next_is_numeric = parts[i + 1].isdigit()
        child_factory = list if next_is_numeric else dict

        if isinstance(target, list):
            # In a list: `part` is the integer index of our slot.
            idx = int(part)
            # Pad with None so out-of-order assignments work
            # (e.g. spans.2 set before spans.0).
            while len(target) <= idx:
                target.append(None)
            # Create or replace the slot so it's the right kind.
            if not isinstance(target[idx], child_factory):
                target[idx] = child_factory()
            target = target[idx]
        else:
            # In a dict: `part` is the string key.
            existing = target.get(part)
            if not isinstance(existing, child_factory):
                existing = child_factory()
                target[part] = existing
            target = existing

    # Drop `value` at the final position. Same dict-vs-list split as
    # above — depends on what `target` ended up as after the walk.
    leaf = parts[-1]
    if isinstance(target, list):
        idx = int(leaf)
        while len(target) <= idx:
            target.append(None)
        target[idx] = value
    else:
        target[leaf] = value


class SpacedPlaceholderPositionError(ValueError):
    """A mapped ``{{Field Name}}`` placeholder is used other than on its own."""

    reason = "spaced_field_not_standalone"


class SpacedPlaceholderUnclassifiableError(ValueError):
    """Jinja cannot tokenize the template, so a mapped placeholder's position is unknown.

    Such a template is sent as plain text: see
    ``bind_spaced_placeholders_as_text``.
    """

    reason = "unreadable"


def _unused_name(
    prefix: str, taken: Callable[[str], bool], start: int = 0
) -> tuple[str, int]:
    """First ``<prefix><n>`` (n >= start) for which ``taken(name)`` is false."""
    counter = start
    while True:
        name = f"{prefix}{counter}"
        counter += 1
        if not taken(name):
            return name, counter


# Where Jinja reads a mapped spaced placeholder.
_STANDALONE = "standalone"  # a variable block holding only the placeholder
_COMMENT = "comment"  # inside a comment, which Jinja drops
_OTHER = "other"  # anywhere else: not supported

# Written in place of a mapped placeholder inside a comment.
_COMMENT_FILLER = "_"


def _probe_names(template: str, count: int) -> list[str]:
    """``count`` identifiers absent from ``template``; none contains another."""
    probes: list[str] = []
    counter = 0
    while len(probes) < count:
        probe = f"{_PROBE_PREFIX}{counter}x"
        counter += 1
        if probe not in template:
            probes.append(probe)
    return probes


def _with_probes(
    template: str,
    matches: list[re.Match[str]],
    probes: list[str],
    wrap: Callable[[str], str],
) -> str:
    """``template`` with each match replaced by ``wrap(probe)``."""
    pieces = []
    position = 0
    for match, probe in zip(matches, probes, strict=True):
        pieces.append(template[position : match.start()])
        pieces.append(wrap(probe))
        position = match.end()
    pieces.append(template[position:])
    return "".join(pieces)


def _placeholder_positions(
    template: str, matches: list[re.Match[str]], env: jinja2.Environment
) -> list[str]:
    """Classify each match as standalone, comment or other, as ``env`` lexes it.

    Each match becomes ``{{ <probe> }}`` and the result is tokenized. A probe
    that is the only token of a variable block is standalone. A probe found
    in no token was inside a comment. Anything else (a tag, an expression, a
    quoted string, a raw block, an extra ``{`` before it) is other.

    If the lexer rejects that template, the template with each match pasted
    as plain text (what pasting an ordinary value gives) is tokenized too.
    When that one is accepted, the placeholder's own braces are what break
    the template (``{{{Field Name}}``), so every match is other. When it is
    rejected as well, no match can be classified (it may sit in a string, a
    raw block or an expression the lexer never reached) and
    ``SpacedPlaceholderUnclassifiableError`` is raised.

    A match classified as other also raises
    ``SpacedPlaceholderUnclassifiableError`` when Jinja cannot parse the
    pasted template (``{{ output and {{Field Name}}`` with no closing
    ``}}``): the template cannot be read as a whole, so it goes out as
    plain text rather than as a position error.
    """
    probes = _probe_names(template, len(matches))
    wrapped = _with_probes(template, matches, probes, lambda p: "{{ " + p + " }}")
    pasted = _with_probes(template, matches, probes, lambda p: p)
    try:
        tokens = list(env.lexer.tokenize(env.preprocess(wrapped)))
    except jinja2.TemplateSyntaxError:
        try:
            list(env.lexer.tokenize(env.preprocess(pasted)))
        except jinja2.TemplateSyntaxError as exc:
            raise SpacedPlaceholderUnclassifiableError(
                "the template cannot be tokenized"
            ) from exc
        positions = [_OTHER] * len(matches)
    else:
        standalone = {
            token.value
            for before, token, after in zip(
                tokens, tokens[1:], tokens[2:], strict=False
            )
            if before.type == "variable_begin"
            and token.type == "name"
            and after.type == "variable_end"
        }
        seen: set[str] = set()
        for token in tokens:
            if isinstance(token.value, str):
                seen.update(p for p in probes if p in token.value)
        positions = [
            _STANDALONE
            if probe in standalone
            else _OTHER
            if probe in seen
            else _COMMENT
            for probe in probes
        ]
    if _OTHER in positions:
        try:
            env.parse(pasted)
        except jinja2.TemplateSyntaxError as exc:
            raise SpacedPlaceholderUnclassifiableError(
                "the template cannot be parsed"
            ) from exc
    return positions


def bind_spaced_placeholders(
    template: str,
    safe_context: dict,
    fallback: dict | None = None,
    env: jinja2.Environment | None = None,
) -> tuple[str, dict[str, str]]:
    """Bind mapped ``{{Field Name}}`` placeholders to their values as render data.

    Jinja variable names cannot contain spaces or hyphens, so each ``{{ ... }}``
    whose stripped name contains one and is mapped in ``safe_context`` (or,
    when an earlier render consumed it, in ``fallback``) is handled here,
    by where ``env`` (default: a plain ``jinja2.Environment``) lexes it:

    - On its own, as a variable block with any whitespace inside the braces:
      the value's leading and trailing whitespace are written as template
      text and the rest is output by a generated ``{{ fi_spaced_field_<n> }}``.
      Jinja trims and joins lines exactly as when the value was pasted into
      the template, but braces or tags inside the value are never parsed.
    - Inside a comment: replaced by the fixed filler ``_``, never by the
      value or the authored text, so no ``#}`` or ``-#}`` is formed or
      broken. Jinja drops the comment, and neither the placeholder, text
      from the field name nor the value reaches the plain-text fallback.
    - Anywhere else (a tag, an expression, a quoted string, a raw block, an
      extra ``{`` before it): ``SpacedPlaceholderPositionError``.
    - In a template ``env`` cannot tokenize even with the placeholders pasted
      as plain text, or, with a placeholder in another position, cannot
      parse with them pasted: ``SpacedPlaceholderUnclassifiableError``, since
      the template cannot be read as a whole. Send it with
      ``bind_spaced_placeholders_as_text``.

    Mapped spaced keys are popped from ``safe_context``. Returns the template
    and ``bindings`` (generated name to value text); render with
    ``render_variables``. An unmapped ``{{ Field Name }}`` becomes
    ``{{Field Name}}``, as before; every other placeholder is left
    byte-for-byte.
    """
    fallback = fallback or {}
    template, matches, names = _mapped_spaced_matches(template, safe_context, fallback)
    if not matches:
        return template, {}

    positions = _placeholder_positions(template, matches, env or _DEFAULT_ENV)
    if _OTHER in positions:
        raise SpacedPlaceholderPositionError(
            "a mapped spaced placeholder is not on its own"
        )

    bindings: dict[str, str] = {}
    name_for = _binding_namer(template, safe_context, fallback, bindings)
    pieces = []
    position = 0
    for match, stripped, where in zip(matches, names, positions, strict=True):
        pieces.append(template[position : match.start()])
        position = match.end()
        if where == _COMMENT:
            # A fixed filler, never the value or the authored text: a name
            # such as ``Order #`` would close the comment, and an empty
            # string could join a ``#`` before it to a ``}`` after it.
            pieces.append(_COMMENT_FILLER)
            continue
        value = str(
            safe_context[stripped] if stripped in safe_context else fallback[stripped]
        )
        core = value.strip()
        core_start = len(value) - len(value.lstrip())
        pieces.append(value[:core_start])
        if core:
            pieces.append("{{ " + name_for(stripped, core) + " }}")
        pieces.append(value[core_start + len(core) :])
    pieces.append(template[position:])

    for stripped in names:
        safe_context.pop(stripped, None)
    return "".join(pieces), bindings


def bind_spaced_placeholders_as_text(
    template: str, safe_context: dict, fallback: dict | None = None
) -> tuple[str, dict[str, str]]:
    """Prepare a template Jinja cannot read for the plain-text fallback.

    Use it when ``bind_spaced_placeholders`` raises
    ``SpacedPlaceholderUnclassifiableError``; the result must go to
    ``replace_placeholders_literally`` and never to Jinja. Every mapped
    spaced placeholder, wherever it sits, becomes a generated
    ``{{ fi_spaced_field_<n> }}`` bound to the whole value text, so the
    value is filled in as written (as ``dev`` pasted it) and nothing inside
    it is substituted again. Unmapped placeholders and popped keys are
    handled as in ``bind_spaced_placeholders``.
    """
    fallback = fallback or {}
    template, matches, names = _mapped_spaced_matches(template, safe_context, fallback)
    bindings: dict[str, str] = {}
    name_for = _binding_namer(template, safe_context, fallback, bindings)
    pieces = []
    position = 0
    for match, stripped in zip(matches, names, strict=True):
        pieces.append(template[position : match.start()])
        position = match.end()
        value = str(
            safe_context[stripped] if stripped in safe_context else fallback[stripped]
        )
        pieces.append("{{ " + name_for(stripped, value) + " }}")
    pieces.append(template[position:])

    for stripped in names:
        safe_context.pop(stripped, None)
    return "".join(pieces), bindings


class NotSent(jinja2.ChainableUndefined):
    """An input that nobody sent, inside a template: undefined, false, empty and equal
    to an empty text, as an author expects."""

    __slots__ = ()

    def __str__(self) -> str:
        return ""

    def __repr__(self) -> str:
        # In an object that is printed it stands for the empty text it always was.
        return "''"

    def __call__(self, *args: Any, **kwargs: Any) -> NotSent:  # type: ignore[override]
        # "context.strip()" and "context.lower()" are as empty as it is.
        return self

    # Jinja types these as never returning, because its own always raise.
    def __int__(self) -> int:  # type: ignore[override]
        return 0

    def __float__(self) -> float:  # type: ignore[override]
        return 0.0

    def __eq__(self, other: object) -> bool:
        return other is None or other == "" or isinstance(other, NotSent)

    __hash__ = jinja2.ChainableUndefined.__hash__

    def __ne__(self, other: object) -> bool:
        return not self == other

    def _is_not(self, other: Any) -> bool:
        return False

    __lt__ = __le__ = __gt__ = __ge__ = _is_not  # type: ignore[assignment]


def is_none(value: Any) -> bool:
    """The test "is none" of a template, for which an input that nobody sent is none."""
    return value is None or isinstance(value, NotSent)


def mark_as_not_sent(context: dict[str, Any], keys: Iterable[str]) -> None:
    """Put ``NotSent`` for ``keys`` into ``context``, whose values stay as they are for
    everybody else. A "user.name" that the object "user" holds was sent."""
    copied: set[str] = set()
    for key in keys:
        root, *path = key.split(".")
        value = context.get(root)
        if path and isinstance(value, (dict, list)):
            if _holds(value, path):
                context.pop(key, None)
                continue
            if root not in copied:
                # The field is written into it later.
                context[root] = copy.deepcopy(value)
                copied.add(root)
        context[key] = NotSent(name=key)


def _holds(value: Any, path: list[str]) -> bool:
    for part in path:
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return False
    return True


def as_empty_texts(value: Any) -> Any:
    """``value`` with an empty text for each input that nobody sent."""
    if isinstance(value, NotSent):
        return ""
    if isinstance(value, dict):
        return {key: as_empty_texts(one) for key, one in value.items()}
    if isinstance(value, list):
        return [as_empty_texts(one) for one in value]
    return value


class _NotSentText(str):
    """The same as the empty text that an LLM judge fills in, for a template that does
    what only a text can: ``context|tojson`` or ``context * 2``. And a ``text`` made
    with such an input: ``{% set about = 'Context: ' + context %}``."""

    key: str

    def __new__(cls, key: str, text: str = "") -> _NotSentText:
        value = super().__new__(cls, text)
        value.key = key
        return value


class _Anything(jinja2.ChainableUndefined):
    """An input that was sent and has every field."""

    __slots__ = ()

    def __str__(self) -> str:
        return "x"

    def __bool__(self) -> bool:
        return True

    def __len__(self) -> int:
        return 1

    def __iter__(self) -> Iterator[Any]:
        yield self

    def __call__(self, *args: Any, **kwargs: Any) -> _Anything:  # type: ignore[override]
        return self


# What an input can be when it is there.
_SAMPLES: tuple[Any, ...] = ("x", "word " * 2_000, 1, 1_000_000, _Anything(name="x"))

_NEEDED, _SAID, _MADE_WITH = "fi_needed", "fi_said", "fi_made_with"

# What such a filter or method shows of its arguments: all of them.
_SHOWS_ARGUMENTS = frozenset({"format", "join", "replace"})


def _what_is_shown(node: jinja2.nodes.Node) -> Iterator[jinja2.nodes.Expr]:
    """The values that ``{{ node }}`` shows, in whatever form. What an ``or``, a
    ``default`` or an inline ``if`` shows is known only when it is done."""
    if isinstance(node, (jinja2.nodes.Name, jinja2.nodes.Getattr)):
        yield node
    elif isinstance(node, jinja2.nodes.Filter):
        if node.name not in ("default", "d") and node.node is not None:
            yield from _what_is_shown(node.node)
            if node.name in _SHOWS_ARGUMENTS:
                yield from _all_shown(node.args)
    elif isinstance(node, (jinja2.nodes.Concat, jinja2.nodes.List)):
        yield from _all_shown(
            node.nodes if isinstance(node, jinja2.nodes.Concat) else node.items
        )
    elif isinstance(node, jinja2.nodes.Tuple):
        yield from _all_shown(node.items)
    elif isinstance(node, jinja2.nodes.Dict):
        yield from _all_shown(pair.value for pair in node.items)
    elif isinstance(node, (jinja2.nodes.And, jinja2.nodes.Or, jinja2.nodes.Not)):
        return
    elif isinstance(node, jinja2.nodes.BinExpr):
        yield from _all_shown((node.left, node.right))
    elif isinstance(node, (jinja2.nodes.Getitem, jinja2.nodes.UnaryExpr)):
        yield from _what_is_shown(node.node)
    elif isinstance(node, jinja2.nodes.Call) and isinstance(
        node.node, jinja2.nodes.Getattr
    ):
        # "{{ context.strip() }}" shows the context.
        yield from _what_is_shown(node.node.node)
        if node.node.attr in _SHOWS_ARGUMENTS:
            yield from _all_shown(node.args)


def _all_shown(nodes: Iterable[jinja2.nodes.Node]) -> Iterator[jinja2.nodes.Expr]:
    for node in nodes:
        yield from _what_is_shown(node)


class _NoteNeeded(NodeTransformer):
    """Makes a template report each missing input that it prints or loops over, and
    each text of its author that it says."""

    def __init__(self) -> None:
        self._texts = 0

    def _said(self, node: jinja2.nodes.Expr, text: object) -> jinja2.nodes.Expr:
        """``node``, reported when it is said and holds a word."""
        if not isinstance(text, str) or not any(map(str.isalnum, text)):
            return node
        self._texts += 1
        number = jinja2.nodes.Const(self._texts, lineno=node.lineno)
        return jinja2.nodes.Filter(
            node, _SAID, [number], [], None, None, lineno=node.lineno
        )

    def visit_CondExpr(self, node: jinja2.nodes.CondExpr) -> jinja2.nodes.Node:
        self.generic_visit(node)
        if isinstance(node.expr1, jinja2.nodes.Const):
            node.expr1 = self._said(node.expr1, node.expr1.value)
        if isinstance(node.expr2, jinja2.nodes.Const):
            node.expr2 = self._said(node.expr2, node.expr2.value)
        return node

    @staticmethod
    def _noted(node: jinja2.nodes.Node) -> jinja2.nodes.Filter:
        return jinja2.nodes.Filter(
            node, _NEEDED, [], [], None, None, lineno=node.lineno
        )

    def visit_Output(self, node: jinja2.nodes.Output) -> jinja2.nodes.Node:
        self.generic_visit(node)
        printed: list[jinja2.nodes.Expr] = []
        for one in node.nodes:
            if isinstance(one, jinja2.nodes.TemplateData):
                said = self._said(jinja2.nodes.Const("", lineno=one.lineno), one.data)
                printed += [one, said]
                continue
            printed += [self._noted(part) for part in _what_is_shown(one)]
            printed.append(self._noted(one))
        node.nodes = printed
        return node

    def visit_For(
        self, node: jinja2.nodes.For
    ) -> jinja2.nodes.Node | list[jinja2.nodes.Node]:
        self.generic_visit(node)
        if node.else_:
            return node
        # "docs|sort" gives an ordinary empty list. The parts are looked at before it.
        parts = [self._noted(part) for part in _what_is_shown(node.iter)]
        node.iter = self._noted(node.iter)
        if not parts:
            return node
        return [jinja2.nodes.Output(parts, lineno=node.lineno), node]

    def visit_Assign(self, node: jinja2.nodes.Assign) -> jinja2.nodes.Node:
        """``{% set about = context|trim %}`` prints the context where it prints
        ``about``."""
        self.generic_visit(node)
        parts = [*_what_is_shown(node.node)]
        if isinstance(node.target, jinja2.nodes.Name) and parts:
            node.node = jinja2.nodes.Filter(
                node.node, _MADE_WITH, parts, [], None, None, lineno=node.lineno
            )
        return node


def _path_of(node: jinja2.nodes.Node) -> str | None:
    """``user.name`` for the node that reads it, None for anything but a name."""
    parts: list[str] = []
    while not isinstance(node, jinja2.nodes.Name):
        if isinstance(node, jinja2.nodes.Getattr):
            parts.append(node.attr)
        elif isinstance(node, jinja2.nodes.Getitem) and isinstance(
            node.arg, jinja2.nodes.Const
        ):
            parts.append(str(node.arg.value))
        else:
            return None
        node = node.node
    return ".".join([node.name, *reversed(parts)])


def handled_when_missing(
    missing: Iterable[str],
    templates: Iterable[str | None],
    values: Mapping[str, Any],
    *,
    parse_json: bool = False,
) -> set[str]:
    """Those of the ``missing`` inputs without which the templates still say all they
    have to say. ``values`` are the inputs that were sent, and ``parse_json`` is for
    templates that get a JSON text as an object.

    Each template is filled in with what was sent. An input is needed when that prints
    it or loops over it. It is not when the author says something that they say only
    without it: "There is no context: judge the answer alone", in an ``else``, behind
    ``not``, ``== ''`` or ``|length == 0``. To know that, the template is filled in once
    more for each of some values the input could have. It is needed as well when no
    template names it, for then the judge cannot know that it is missing. A template
    that Jinja cannot read, or that fails, handles nothing.
    """
    missing = {key for key in missing if isinstance(key, str)}
    if not missing:
        return set()
    needed: set[str] = set()
    named: set[str] = set()
    explained: set[str] = set()
    printed: set[str] = set()
    said: set[int] = set()

    def note(value: Any) -> Any:
        if isinstance(value, NotSent):
            printed.add(str(value._undefined_name))
        elif isinstance(value, _NotSentText):
            printed.add(value.key)
        return value

    # With the context, or Jinja would work it out once, while it compiles.
    @jinja2.pass_context
    def say(context: Any, value: Any, number: int) -> Any:
        said.add(number)
        return value

    def made_with(value: Any, *parts: Any) -> Any:
        keys = [
            part.key
            if isinstance(part, _NotSentText)
            else str(getattr(part, "_undefined_name", ""))
            for part in parts
            if isinstance(part, (NotSent, _NotSentText))
        ]
        if not keys or isinstance(value, (NotSent, _NotSentText)):
            return value
        if isinstance(value, str):
            return _NotSentText(keys[0], value)
        return NotSent(name=keys[0]) if value in ([], (), {}) else value

    def is_defined(value: Any) -> bool:
        return isinstance(value, _Anything) or not isinstance(value, jinja2.Undefined)

    env = SandboxedEnvironment(undefined=jinja2.ChainableUndefined, finalize=_as_text)
    env.filters |= {_NEEDED: note, _SAID: say, _MADE_WITH: made_with}
    env.tests["none"] = is_none
    env.tests["defined"] = is_defined
    env.tests["undefined"] = lambda value: not is_defined(value)
    given = {key: value for key, value in values.items() if key not in missing}
    if parse_json:
        given = {key: _as_object(value) for key, value in given.items()}
    # ``{{Field Name}}`` is ours, and no name for Jinja.
    spaced = {
        key: f"fi_spaced_{number}"
        for number, key in enumerate((*given, *sorted(missing)))
        if is_printed_only(key)
    }

    def own(match: re.Match[str]) -> str:
        name = spaced.get(match[1].strip())
        return f"{{{{ {name} }}}}" if name else match[0]

    def fill_in(template: jinja2.Template, absent: Mapping[str, Any]) -> None:
        """Leaves what was missed in ``printed``, and in ``said`` what the author says."""
        printed.clear()
        said.clear()
        inputs = {**given, **absent}
        dotted = [key for key in inputs if "." in key and key not in spaced]
        context = {spaced.get(k, k): v for k, v in inputs.items() if k not in dotted}
        for root in {key.split(".")[0] for key in dotted} & given.keys():
            # A field is written into it, and the next one wants it as it was sent.
            context[root] = copy.deepcopy(context[root])
        for key in dotted:
            nest_dotted_value(context, key.split("."), inputs[key])
        template.render(context)

    for source in templates:
        if not source:
            continue
        try:
            tree = env.parse(PLACEHOLDER_PATTERN.sub(own, source))
            read = jinja2.meta.find_undeclared_variables(tree)
            paths = {
                _path_of(node)
                for node in tree.find_all(
                    (jinja2.nodes.Name, jinja2.nodes.Getattr, jinja2.nodes.Getitem)
                )
            }
            for key in missing:
                name = spaced.get(key, key)
                if name in paths and name.split(".")[0] in read:
                    named.add(key)
            tree = _NoteNeeded().visit(tree)
            tree.set_environment(env)
            template = env.from_string(tree)
            try:
                absent: dict[str, Any] = {key: NotSent(name=key) for key in missing}
                fill_in(template, absent)
            except Exception:  # noqa: BLE001 - it does what only a text can
                absent = {key: _NotSentText(key) for key in missing}
                fill_in(template, absent)
        except Exception:  # noqa: BLE001 - the real rendering says what is wrong
            return set()
        here, without = set(printed), set(said)
        needed |= here
        for key in here:
            left = set(without)
            worked = False
            for sample in _SAMPLES:
                try:
                    fill_in(template, {**absent, key: sample})
                except Exception:  # noqa: BLE001, S112 - not a value for this template
                    continue
                worked = True
                left -= said
            if worked and left:
                explained.add(key)
    return {key for key in named if key not in needed or key in explained}


def _as_object(value: Any) -> Any:
    """A JSON text as the object that a Jinja template gets for it."""
    if isinstance(value, str) and value.strip()[:1] in ("[", "{"):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return value


def _as_text(value: Any) -> Any:
    return "" if isinstance(value, jinja2.Undefined) else value


def is_printed_only(name: str) -> bool:
    """Whether a mapped name can only stand on its own, as ``{{name}}``: Jinja reads
    "agent answer" as two names and "agent-answer" as a subtraction."""
    return " " in name or "-" in name


def _mapped_spaced_matches(
    template: str, safe_context: dict, fallback: dict
) -> tuple[str, list[re.Match[str]], list[str]]:
    """The template with unmapped spaced placeholders as before, and its mapped ones."""

    def unmapped_as_before(match: re.Match[str]) -> str:
        # An unmapped ``{{ Field Name }}`` was always written back as
        # ``{{Field Name}}``; keep that text.
        stripped = match.group(1).strip()
        if (
            " " in stripped
            and stripped not in safe_context
            and stripped not in fallback
            and match.group(0) == "{{ " + stripped + " }}"
        ):
            return "{{" + stripped + "}}"
        return match.group(0)

    template = PLACEHOLDER_PATTERN.sub(unmapped_as_before, template)
    matches = []
    names = []
    for match in PLACEHOLDER_PATTERN.finditer(template):
        stripped = match.group(1).strip()
        if is_printed_only(stripped) and (
            stripped in safe_context or stripped in fallback
        ):
            matches.append(match)
            names.append(stripped)
    return template, matches, names


def _binding_namer(
    template: str, safe_context: dict, fallback: dict, bindings: dict[str, str]
) -> Callable[[str, str], str]:
    """``name_for(field, text)``: one generated name per field, recorded in ``bindings``."""
    internal_names: dict[str, str] = {}
    counter = 0

    def name_for(stripped: str, text: str) -> str:
        nonlocal counter
        if stripped not in internal_names:
            name, counter = _unused_name(
                SPACED_FIELD_PREFIX,
                lambda candidate: (
                    candidate in safe_context
                    or candidate in fallback
                    or candidate in bindings
                    or candidate in template
                ),
                counter,
            )
            internal_names[stripped] = name
            bindings[name] = text
        return internal_names[stripped]

    return name_for


def render_variables(
    context: dict, bindings: dict[str, str], env: jinja2.Environment | None = None
) -> dict[str, Any]:
    """``context`` plus ``bindings``, each output the way Jinja outputs template text.

    Line breaks use the environment's newline sequence, and the text is
    ``Markup`` so autoescaping leaves it as written. ``Markup`` only skips
    escaping; the text is still never parsed as template source.
    """
    newline = (env or _DEFAULT_ENV).newline_sequence
    return {
        **context,
        **{
            name: Markup(newline.join(_NEWLINES.split(text)))
            for name, text in bindings.items()
        },
    }


def replace_placeholders_literally(
    template: str, context: dict, bindings: dict[str, Any] | None = None
) -> str:
    """Plain-text substitution for templates Jinja could not render.

    Known ``{{key}}`` / ``{{ key }}`` placeholders are replaced with
    ``str(value)``. Placeholders created by ``bind_spaced_placeholders`` or
    ``bind_spaced_placeholders_as_text`` are split out first and filled
    last, so their values are never scanned for further placeholders.
    """

    def replace_known(text: str) -> str:
        for key, value in context.items():
            text = text.replace("{{" + key + "}}", str(value))
            text = text.replace("{{ " + key + " }}", str(value))
        return text

    if not bindings:
        return replace_known(template)

    tokens = {"{{ " + name + " }}": str(value) for name, value in bindings.items()}
    alternatives = sorted(tokens, key=len, reverse=True)
    splitter = re.compile("(" + "|".join(map(re.escape, alternatives)) + ")")
    pieces = splitter.split(template)
    # re.split with one capture group alternates text, token, text, ...
    return "".join(
        tokens[piece] if index % 2 else replace_known(piece)
        for index, piece in enumerate(pieces)
    )
