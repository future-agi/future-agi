"""Shared helpers for Jinja-based prompt rendering across evaluators."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import jinja2
from markupsafe import Markup

# ``{{ ... }}`` placeholder; group 1 is the inner text.
PLACEHOLDER_PATTERN = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")

_SPACED_FIELD_PREFIX = "fi_spaced_field_"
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

    Jinja variable names cannot contain spaces, so each ``{{ ... }}`` whose
    stripped name contains a space and is mapped in ``safe_context`` (or,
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
        if " " in stripped and (stripped in safe_context or stripped in fallback):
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
                _SPACED_FIELD_PREFIX,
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
