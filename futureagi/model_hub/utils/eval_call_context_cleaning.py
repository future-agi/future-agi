"""URL cleaning for unattributed ``call_context`` payloads in eval inputs.

Matches the ``call_context`` URL stripping rules used on eval playground runs
that name no simulation call: every URL is removed via ``without_urls``
(including URL-keyed dict entries and JSON-in-text), and if any normalised
string still contains ``://`` the context is omitted (``None``).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from simulate.utils.recording_visibility import normalised_text, without_urls

_NESTED_INPUT_KEYS = ("mapping", "config", "params", "configuration")
_MAX_INPUT_DEPTH = 8


def _strings_in(value: Any) -> Iterator[str]:
    """Every string in ``value``, dict keys included."""
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack.extend(key for key in item if isinstance(key, str))
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)


def clean_idless_call_context(call_context: Any) -> Any:
    """Return ``call_context`` with every URL stripped, or ``None`` if any remains."""
    if call_context is None:
        return None
    served = without_urls(call_context)
    if any("://" in normalised_text(text) for text in _strings_in(served)):
        return None
    return served


def without_call_context_urls(
    run_input: dict[str, Any],
    *,
    _depth: int = 0,
) -> dict[str, Any]:
    """Return ``run_input`` with URLs stripped from any nested ``call_context``.

    Inspects ``call_context`` directly and recursively inside ``mapping``,
    ``config``, ``params``, and ``configuration`` sub-dicts. Does not mutate
    ``run_input``, returning it as-is when no ``call_context`` entry is present.
    """
    served = run_input
    if run_input.get("call_context") is not None:
        served = dict(run_input)
        cleaned = clean_idless_call_context(served.pop("call_context"))
        if cleaned is not None:
            served["call_context"] = cleaned
    if _depth < _MAX_INPUT_DEPTH:
        for key in _NESTED_INPUT_KEYS:
            nested = run_input.get(key)
            if isinstance(nested, dict):
                cleaned_nested = without_call_context_urls(nested, _depth=_depth + 1)
                if cleaned_nested is not nested:
                    if served is run_input:
                        served = dict(run_input)
                    served[key] = cleaned_nested
    return served
