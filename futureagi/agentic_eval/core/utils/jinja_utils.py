"""Shared helpers for Jinja-based prompt rendering across evaluators."""

from __future__ import annotations

import re
from typing import Any

# ``{{ ... }}`` placeholder; group 1 is the inner text.
PLACEHOLDER_PATTERN = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")

_SPACED_FIELD_PREFIX = "fi_spaced_field_"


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


def bind_spaced_placeholders(
    template: str, safe_context: dict, fallback: dict | None = None
) -> tuple[str, dict[str, str]]:
    """Point mapped ``{{Field Name}}`` placeholders at generated render variables.

    Jinja variable names cannot contain spaces, so each placeholder whose
    stripped name contains a space and is mapped in ``safe_context`` (or, when
    an earlier render consumed it, in ``fallback``) is rewritten to
    ``{{ fi_spaced_field_<n> }}``. The value is returned in ``bindings`` and is
    passed to ``render()``, so it is output as data: braces or tags inside the
    value are never parsed as template source.

    The spaced key is popped from ``safe_context``. Every other placeholder,
    including unmapped spaced names and expressions such as
    ``{{ name | upper }}``, is left byte-for-byte unchanged.
    """
    fallback = fallback or {}
    bindings: dict[str, str] = {}
    internal_names: dict[str, str] = {}
    counter = 0

    def next_internal_name() -> str:
        nonlocal counter
        while True:
            name = f"{_SPACED_FIELD_PREFIX}{counter}"
            counter += 1
            if (
                name not in safe_context
                and name not in fallback
                and name not in bindings
                and name not in template
            ):
                return name

    def bind(match: re.Match[str]) -> str:
        stripped = match.group(1).strip()
        if " " not in stripped:
            return match.group(0)
        if stripped not in internal_names:
            if stripped in safe_context:
                value = safe_context.pop(stripped)
            elif stripped in fallback:
                value = fallback[stripped]
            else:
                return match.group(0)
            name = next_internal_name()
            internal_names[stripped] = name
            bindings[name] = str(value)
        return "{{ " + internal_names[stripped] + " }}"

    return PLACEHOLDER_PATTERN.sub(bind, template), bindings


def replace_placeholders_literally(
    template: str, context: dict, bindings: dict[str, str] | None = None
) -> str:
    """Plain-text substitution for templates Jinja could not render.

    Known ``{{key}}`` / ``{{ key }}`` placeholders are replaced with
    ``str(value)``. Placeholders created by ``bind_spaced_placeholders`` are
    split out first and filled last, so their values are never scanned for
    further placeholders.
    """

    def replace_known(text: str) -> str:
        for key, value in context.items():
            text = text.replace("{{" + key + "}}", str(value))
            text = text.replace("{{ " + key + " }}", str(value))
        return text

    if not bindings:
        return replace_known(template)

    tokens = {"{{ " + name + " }}": value for name, value in bindings.items()}
    alternatives = sorted(tokens, key=len, reverse=True)
    splitter = re.compile("(" + "|".join(map(re.escape, alternatives)) + ")")
    pieces = splitter.split(template)
    # re.split with one capture group alternates text, token, text, ...
    return "".join(
        tokens[piece] if index % 2 else replace_known(piece)
        for index, piece in enumerate(pieces)
    )
